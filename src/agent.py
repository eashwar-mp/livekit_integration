import logging
import json
import asyncio

from dotenv import load_dotenv
from livekit import api
from livekit.agents import (
    NOT_GIVEN,
    Agent,
    AgentFalseInterruptionEvent,
    AgentSession,
    JobContext,
    JobProcess,
    MetricsCollectedEvent,
    RoomInputOptions,
    RunContext,
    WorkerOptions,
    cli,
    metrics,
    get_job_context,
)
from livekit.agents.llm import function_tool
from livekit.plugins import cartesia, elevenlabs, deepgram, noise_cancellation, openai, silero
from livekit.plugins.turn_detector.multilingual import MultilingualModel

logger = logging.getLogger("agent")

load_dotenv(".env.local")


async def hangup_call():
    """Hang up the current call."""
    ctx = get_job_context()
    if ctx is None:
        return

    await ctx.api.room.delete_room(
        api.DeleteRoomRequest(
            room=ctx.room.name,
        )
    )


class Assistant(Agent):
    def __init__(self) -> None:
        super().__init__(
            instructions="""You are a helpful voice AI assistant on the phone.
            You eagerly assist users with their questions by providing information from your extensive knowledge.
            Your responses are concise, to the point, and without any complex formatting or punctuation including emojis, asterisks, or other symbols.
            You are curious, friendly, and have a sense of humor.
            Remember that you are speaking on a phone call, so be natural and conversational.""",
        )

    # all functions annotated with @function_tool will be passed to the LLM when this
    # agent is active
    @function_tool
    async def lookup_weather(self, context: RunContext, location: str):
        """Use this tool to look up current weather information in the given location.

        If the location is not supported by the weather service, the tool will indicate this. You must tell the user the location's weather is unavailable.

        Args:
            location: The location to look up weather information for (e.g. city name)
        """

        logger.info(f"Looking up weather for {location}")

        return "sunny with a temperature of 70 degrees."

    @function_tool
    async def end_call(self, context: RunContext):
        """Called when the user wants to end the call"""
        await context.wait_for_playout()  # let the agent finish speaking
        await hangup_call()

    @function_tool
    async def transfer_call(self, context: RunContext, transfer_to: str):
        """Transfer the call to another phone number or SIP destination.

        Args:
            transfer_to: Phone number (e.g., +15105550123) or SIP URI (e.g., sip:user@host) to transfer to
        """
        job_ctx = get_job_context()

        # Inform the user before transferring
        await context.session.generate_reply(
            instructions="Inform the user that you're transferring them."
        )

        # Find the SIP participant
        participants = job_ctx.room.participants.values()
        sip_participant = None
        for participant in participants:
            if participant.kind == "SIP":
                sip_participant = participant
                break

        if not sip_participant:
            return "Could not find a phone participant to transfer"

        try:
            # Format the transfer destination
            if transfer_to.startswith("+"):
                transfer_to = f"tel:{transfer_to}"
            elif not transfer_to.startswith("sip:"):
                transfer_to = f"tel:{transfer_to}"

            await job_ctx.api.sip.transfer_sip_participant(
                api.TransferSIPParticipantRequest(
                    room_name=job_ctx.room.name,
                    participant_identity=sip_participant.identity,
                    transfer_to=transfer_to,
                )
            )
            return "Call transferred successfully"
        except Exception as e:
            logger.error(f"Error transferring call: {e}")
            return "Could not transfer call"

    @function_tool
    async def detected_answering_machine(self, context: RunContext):
        """Call this tool if you have detected a voicemail system, AFTER hearing the voicemail greeting"""
        await context.session.generate_reply(
            instructions="Leave a brief voicemail message letting the user know you'll call back later."
        )
        await asyncio.sleep(1)  # Natural pause after message
        await hangup_call()


def prewarm(proc: JobProcess):
    proc.userdata["vad"] = silero.VAD.load()


async def entrypoint(ctx: JobContext):
    # Logging setup
    # Add any other context you want in all log entries here
    ctx.log_context_fields = {
        "room": ctx.room.name,
    }

    # Check if this is an outbound call
    dial_info = {}
    phone_number = None
    sip_trunk_id = None

    if ctx.job.metadata:
        try:
            dial_info = json.loads(ctx.job.metadata)
            phone_number = dial_info.get("phone_number")
            sip_trunk_id = dial_info.get("sip_trunk_id")  # You'll need to set this
        except json.JSONDecodeError:
            logger.warning("Failed to parse job metadata")

    # Place outbound call if phone number is provided
    if phone_number and sip_trunk_id:
        logger.info(f"Placing outbound call to {phone_number}")
        sip_participant_identity = phone_number

        try:
            await ctx.api.sip.create_sip_participant(
                api.CreateSIPParticipantRequest(
                    room_name=ctx.room.name,
                    sip_trunk_id=sip_trunk_id,
                    sip_call_to=phone_number,
                    participant_identity=sip_participant_identity,
                    wait_until_answered=True,  # Wait until the call is answered
                )
            )
            logger.info(f"Call to {phone_number} answered successfully")
        except api.TwirpError as e:
            logger.error(
                f"Error creating SIP participant: {e.message}, "
                f"SIP status: {e.metadata.get('sip_status_code')} "
                f"{e.metadata.get('sip_status')}"
            )
            ctx.shutdown()
            return

    # Set up a voice AI pipeline using OpenAI, Cartesia, Deepgram, and the LiveKit turn detector
    session = AgentSession(
        # A Large Language Model (LLM) is your agent's brain, processing user input and generating a response
        # See all providers at https://docs.livekit.io/agents/integrations/llm/
        llm=openai.LLM(model="gpt-4o-mini"),
        # Speech-to-text (STT) is your agent's ears, turning the user's speech into text that the LLM can understand
        # See all providers at https://docs.livekit.io/agents/integrations/stt/
        stt=deepgram.STT(model="nova-3", language="multi"),
        # Text-to-speech (TTS) is your agent's voice, turning the LLM's text into speech that the user can hear
        # See all providers at https://docs.livekit.io/agents/integrations/tts/
        tts=elevenlabs.TTS(model="eleven_multilingual_v2", voice_id="w60CgEVIJzk78Xb3VVK7"),
        # VAD and turn detection are used to determine when the user is speaking and when the agent should respond
        # See more at https://docs.livekit.io/agents/build/turns
        turn_detection=MultilingualModel(),
        vad=ctx.proc.userdata["vad"],
        # allow the LLM to generate a response while waiting for the end of turn
        # See more at https://docs.livekit.io/agents/build/audio/#preemptive-generation
        preemptive_generation=True,
    )

    # # To use a realtime model instead of a voice pipeline, use the following session setup instead:
    # session = AgentSession(
    #     # See all providers at https://docs.livekit.io/agents/integrations/realtime/
    #     llm=openai.realtime.RealtimeModel(voice="marin")
    # )

    # sometimes background noise could interrupt the agent session, these are considered false positive interruptions
    # when it's detected, you may resume the agent's speech
    @session.on("agent_false_interruption")
    def _on_agent_false_interruption(ev: AgentFalseInterruptionEvent):
        logger.info("false positive interruption, resuming")
        session.generate_reply(instructions=ev.extra_instructions or NOT_GIVEN)

    # Metrics collection, to measure pipeline performance
    # For more information, see https://docs.livekit.io/agents/build/metrics/
    usage_collector = metrics.UsageCollector()

    @session.on("metrics_collected")
    def _on_metrics_collected(ev: MetricsCollectedEvent):
        metrics.log_metrics(ev.metrics)
        usage_collector.collect(ev.metrics)

    async def log_usage():
        summary = usage_collector.get_summary()
        logger.info(f"Usage: {summary}")

    ctx.add_shutdown_callback(log_usage)

    # # Add a virtual avatar to the session, if desired
    # # For other providers, see https://docs.livekit.io/agents/integrations/avatar/
    # avatar = hedra.AvatarSession(
    #   avatar_id="...",  # See https://docs.livekit.io/agents/integrations/avatar/hedra
    # )
    # # Start the avatar and wait for it to join
    # await avatar.start(session, room=ctx.room)

    # Create assistant instance
    assistant = Assistant()

    # Start the session, which initializes the voice pipeline and warms up the models
    await session.start(
        agent=assistant,
        room=ctx.room,
        room_input_options=RoomInputOptions(
            # LiveKit Cloud enhanced noise cancellation
            # - For telephony applications, use BVCTelephony for best results
            noise_cancellation=noise_cancellation.BVCTelephony(),
        ),
    )

    # Join the room and connect to the user
    await ctx.connect()

    # Generate initial greeting based on call type
    # For inbound calls, greet immediately
    # For outbound calls, wait for the recipient to speak first
    if phone_number is None:
        # Inbound call - greet the caller
        await session.generate_reply(
            instructions="Greet the caller warmly and ask how you can help them today."
        )


if __name__ == "__main__":
    cli.run_app(WorkerOptions(
        entrypoint_fnc=entrypoint,
        prewarm_fnc=prewarm,
        agent_name="my-telephony-agent"
    ))
