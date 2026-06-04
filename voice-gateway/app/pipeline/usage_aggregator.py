import structlog
from pipecat.frames.frames import MetricsFrame
from pipecat.metrics.metrics import (
    LLMUsageMetricsData,
    ProcessingMetricsData,
    TTFBMetricsData,
    TTSUsageMetricsData,
)
from pipecat.processors.frame_processor import FrameProcessor, FrameDirection

from app.infra.metrics import (
    processor_processing_seconds,
    processor_ttfb_seconds,
)
from app.usage.tracker import UsageTracker

log = structlog.get_logger()


class UsageAggregator(FrameProcessor):
    def __init__(self, tracker: UsageTracker, **kwargs):
        super().__init__(**kwargs)
        self._tracker = tracker

    async def process_frame(self, frame, direction: FrameDirection):
        if isinstance(frame, MetricsFrame) and hasattr(frame, "data"):
            for data in frame.data:
                if isinstance(data, LLMUsageMetricsData):
                    self._tracker.llm_input_tokens += data.value.prompt_tokens
                    self._tracker.llm_output_tokens += data.value.completion_tokens
                elif isinstance(data, TTSUsageMetricsData):
                    self._tracker.tts_chars += data.value
                elif isinstance(data, TTFBMetricsData):
                    # Ignore the zeroed startup emission (value 0.0, model unset).
                    if data.value > 0:
                        processor_ttfb_seconds.labels(processor=data.processor).observe(data.value)
                        self._tracker.record_ttfb(data.processor, data.value)
                        log.info(
                            "processor_ttfb",
                            processor=data.processor,
                            model=data.model,
                            ttfb_seconds=round(data.value, 4),
                        )
                elif isinstance(data, ProcessingMetricsData):
                    if data.value > 0:
                        processor_processing_seconds.labels(processor=data.processor).observe(data.value)
                        log.info(
                            "processor_processing",
                            processor=data.processor,
                            model=data.model,
                            processing_seconds=round(data.value, 4),
                        )
        await super().process_frame(frame, direction)
        await self.push_frame(frame, direction)
