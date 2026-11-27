import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ai_analyzer import AIAnalyzer
from config import settings
from sources.aggregator import SportsAggregator
import bot as bot_module


async def run_tests() -> None:
    print("1. Collecting matches...")
    agg = SportsAggregator()
    events_20, note_20 = await agg.collect_matches(window_minutes=20, desired_count=4)
    assert len(events_20) == 4, f"Expected 4 matches, got {len(events_20)}"

    print("2. Testing AI analysis with odds and up to 6 events per match...")
    analyzer = AIAnalyzer()
    recs, model_used, fb_used = await analyzer.analyze_matches(events_20[:2])
    assert len(recs) == 2

    for r in recs:
        print(f"\nMatch: {r.match.title}")
        print(f"Events count: {len(r.bets)}")
        assert 3 <= len(r.bets) <= 6, f"Expected 3..6 events, got {len(r.bets)}"
        for b in r.bets:
            print(f"  - {b.bet} | Кэф {b.odds} | {b.probability_pct}% | {b.reasoning[:50]}")
            assert b.odds != "", "Odds should not be empty"

    print("\n3. Testing Telegram HTML formatting (tap-to-copy and odds display)...")
    chunks = bot_module._format_recommendations(recs, 20, model_used, fb_used, note_20)
    assert len(chunks) >= 1
    sample = chunks[0]
    print(sample[:600])
    assert "<code>" in sample and "</code>" in sample, "Match title must be enclosed in <code> for click-to-copy"
    assert "Кэф " in sample, "Odds must be shown for events"
    assert "нажмите для копирования" in sample

    print("\nALL ODDS & CLICK-TO-COPY TESTS PASSED!")


if __name__ == "__main__":
    asyncio.run(run_tests())
