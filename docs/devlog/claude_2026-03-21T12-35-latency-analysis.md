# Latency Analysis: Realtime Voice Pipeline

**Date**: 2026-03-21

## Observed End-to-End Latency (user stops speaking → AI audio starts)

| Exchange | Delay |
|---|---|
| "My name is Titus" → response | 786ms |
| Long Arabic → "بولو!" | 1047ms |
| Short Arabic → response | 709ms |
| Short Arabic → response | 757ms |
| Short Arabic → response | 613ms |
| Short Arabic → response | 1005ms |

- **Min**: 613ms
- **Median**: ~757ms
- **Mean**: ~820ms
- **Max**: 1047ms

Note: callee-perceived latency is ~80-150ms higher (downstream pipeline to Bluetooth speaker).

## Component Breakdown (median ~757ms)

| Component | Estimated | Notes |
|---|---|---|
| Bluetooth HFP (both dirs) | ~30ms | Protocol minimum |
| PipeWire buffering (both dirs) | ~60-80ms | 1-2 quanta per direction |
| pw-record chunk accumulation | ~20ms | 320 samples at 16kHz |
| Resampling + encoding | ~2-4ms | Negligible |
| Network RTT (Saudi→US/EU) | ~50-150ms | Geographically dependent |
| **OpenAI inference (first audio token)** | **~400-600ms** | **Dominates total** |

## Key Takeaways

- OpenAI inference is 53-79% of total latency — not reducible from our side
- Pipeline transport overhead is ~160-280ms round-trip — reasonably efficient
- The 613ms minimum is within ~130ms of the theoretical optimum (~480ms)
- Variance (613-1047ms) is mostly OpenAI inference variability, not pipeline jitter

## Optimization Opportunities (ranked)

1. OpenAI region proximity — EU endpoint could save 30-60ms RTT
2. PipeWire quantum reduction — save ~30-40ms but risk glitches
3. Smaller audio chunks (10ms vs 20ms) — save ~10ms, double message rate
4. pw-play `--latency` flag — ensure minimal buffering
