import os

import structlog
from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.frames.frames import LLMRunFrame

log = structlog.get_logger()
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.runner import PipelineRunner
from pipecat.pipeline.task import PipelineParams, PipelineTask
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import (
    LLMContextAggregatorPair,
    LLMUserAggregatorParams,
)
from pipecat.serializers.protobuf import ProtobufFrameSerializer
from pipecat.services.cartesia.tts import CartesiaTTSService, CartesiaTTSSettings, GenerationConfig
from pipecat.services.deepgram.stt import DeepgramSTTService
from pipecat.services.tts_service import TextAggregationMode
from pipecat.services.google.llm import GoogleLLMService
from pipecat.transports.websocket.fastapi import (
    FastAPIWebsocketParams,
    FastAPIWebsocketTransport,
)

from app.pipeline.tools import (
    calculator_handler,
    get_current_time_handler,
    get_tools_schema,
    get_weather_handler,
    play_audio_handler,
    web_search_handler,
)
from app.pipeline.usage_aggregator import UsageAggregator

SYSTEM_PROMPT = """You are a friendly AI voice assistant. Keep responses very brief (1-2 sentences when possible) for fast, natural conversation. Be conversational and concise.

You have EXACTLY these tools — no others exist:
- play_audio: play a short audio cue
- get_current_time: get the current date and time for any timezone
- get_weather: get current weather for any city
- calculator: evaluate any arithmetic expression
- web_search: search the web for any current or factual information

STRICT RULES:
- Never tell the user you can do something that isn't in the list above.
- If asked about news, use web_search — do NOT say you have a news tool.
- If asked what you can do, only mention the five tools above.
- Summarize web search results naturally — never read out URLs."""


def create_pipeline(websocket, usage_tracker=None):
    deepgram_key = os.getenv("DEEPGRAM_API_KEY")
    google_key = os.getenv("GOOGLE_API_KEY")
    cartesia_key = os.getenv("CARTESIA_API_KEY")
    voice_id = os.getenv("CARTESIA_VOICE_ID", "71a7ad14-091c-4e8e-a314-022ece01c121")
    if not all([deepgram_key, google_key, cartesia_key]):
        raise ValueError("DEEPGRAM_API_KEY, GOOGLE_API_KEY, and CARTESIA_API_KEY must be set")

    transport = FastAPIWebsocketTransport(
        websocket=websocket,
        params=FastAPIWebsocketParams(
            audio_in_enabled=True,
            audio_out_enabled=True,
            add_wav_header=False,
            serializer=ProtobufFrameSerializer(),
        ),
    )

    stt = DeepgramSTTService(api_key=deepgram_key)
    llm = GoogleLLMService(
        api_key=google_key,
        model="gemini-3.1-flash-lite",
    )
    tts = CartesiaTTSService(
        api_key=cartesia_key,
        settings=CartesiaTTSSettings(
            voice=voice_id,
            generation_config=GenerationConfig(speed=1.1),
        ),
        text_aggregation_mode=TextAggregationMode.TOKEN,
    )

    llm.register_function("play_audio", play_audio_handler, cancel_on_interruption=True)
    llm.register_function("get_current_time", get_current_time_handler)
    llm.register_function("get_weather", get_weather_handler)
    llm.register_function("calculator", calculator_handler)
    llm.register_function("web_search", web_search_handler)

    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
    ]
    tools = get_tools_schema()
    context = LLMContext(messages=messages, tools=tools)
    user_aggregator, assistant_aggregator = LLMContextAggregatorPair(
        context,
        user_params=LLMUserAggregatorParams(
            vad_analyzer=SileroVADAnalyzer(),
            user_turn_stop_timeout=0.8,
        ),
    )

    steps = [
        transport.input(),
        stt,
        user_aggregator,
        llm,
        tts,
    ]
    if usage_tracker:
        steps.append(UsageAggregator(usage_tracker))
    steps.extend([transport.output(), assistant_aggregator])
    pipeline = Pipeline(steps)

    task = PipelineTask(
        pipeline,
        params=PipelineParams(
            enable_metrics=True,
            enable_usage_metrics=True,
        ),
    )

    @task.rtvi.event_handler("on_client_ready")
    async def on_client_ready(rtvi):
        log.info("pipeline_event", event="client_ready")
        await task.queue_frames([LLMRunFrame()])

    @transport.event_handler("on_client_connected")
    async def on_client_connected(transport, client):
        log.info("pipeline_event", event="client_connected")

    @transport.event_handler("on_client_disconnected")
    async def on_client_disconnected(transport, client):
        log.info("pipeline_event", event="client_disconnected")
        await task.cancel()

    @task.event_handler("on_first_participant_joined")
    async def on_first_participant_joined(task, participant):
        log.info("pipeline_event", event="first_participant_joined")

    return PipelineRunner(handle_sigint=False), task
