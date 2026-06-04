from dataclasses import dataclass, field


@dataclass
class UsageTracker:
    stt_audio_seconds: float = 0.0
    llm_input_tokens: int = 0
    llm_output_tokens: int = 0
    tts_chars: int = 0
    tool_invocations: int = 0
    # Per-session latency, tracked separately per stage. Each value is that stage's
    # time-to-first-byte (seconds): STT finalize, LLM time-to-first-token, TTS first-byte.
    stt_latency_sum_seconds: float = 0.0
    stt_latency_count: int = 0
    llm_latency_sum_seconds: float = 0.0
    llm_latency_count: int = 0
    tts_latency_sum_seconds: float = 0.0
    tts_latency_count: int = 0

    def record_ttfb(self, processor: str, seconds: float) -> None:
        """Attribute a TTFB measurement to its stage by processor name."""
        if "STT" in processor:
            self.stt_latency_sum_seconds += seconds
            self.stt_latency_count += 1
        elif "LLM" in processor:
            self.llm_latency_sum_seconds += seconds
            self.llm_latency_count += 1
        elif "TTS" in processor:
            self.tts_latency_sum_seconds += seconds
            self.tts_latency_count += 1

    @property
    def avg_stt_latency_seconds(self) -> float:
        return self.stt_latency_sum_seconds / self.stt_latency_count if self.stt_latency_count else 0.0

    @property
    def avg_llm_latency_seconds(self) -> float:
        return self.llm_latency_sum_seconds / self.llm_latency_count if self.llm_latency_count else 0.0

    @property
    def avg_tts_latency_seconds(self) -> float:
        return self.tts_latency_sum_seconds / self.tts_latency_count if self.tts_latency_count else 0.0
