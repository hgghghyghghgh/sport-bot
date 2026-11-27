import asyncio
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ai_analyzer import AIAnalyzer
from config import settings
from sources.aggregator import SportsAggregator
import bot as bot_module


async def run_tests() -> None:
    print("1. Checking bot module & settings...")
    assert settings.admin_id == 6675408667
    assert settings.min_matches == 4 and settings.max_matches == 10
    print("   OK: settings verified")

    print("2. Collecting matches and checking new source scrapers...")
    agg = SportsAggregator()
    events_20, note_20 = await agg.collect_matches(window_minutes=20, desired_count=4)
    stats = agg.get_source_stats()
    print(f"   Aggregator source stats: {stats}")
    print(f"   Collected {len(events_20)} matches (note={note_20!r})")
    assert len(events_20) == 4, f"Expected 4 matches, got {len(events_20)}"
    for ev in events_20:
        print(f"   - [{ev.sport}] {ev.league}: {ev.home_team} vs {ev.away_team}")
        print(f"     sources: {ev.sources}")
        if ev.external_predictions:
            print(f"     external predictions: {ev.external_predictions[:2]}")

    analyzer = AIAnalyzer()

    print("\n3. Testing AI analysis with multi-bet options (3 to 7 per match)...")
    recs, model_used, fb_used = await analyzer.analyze_matches(events_20[:2])
    print(f"   Model used: {model_used}, fallback: {fb_used}, recs count: {len(recs)}")
    assert len(recs) == 2

    for r in recs:
        print(f"\n   Match: {r.match.title}")
        print(f"   Sources: {r.match.sources}")
        print(f"   Total bet options generated: {len(r.bets)}")
        assert 3 <= len(r.bets) <= 7, f"Expected 3..7 bets, got {len(r.bets)}"
        for idx, b in enumerate(r.bets, 1):
            print(f"     {idx}. {b.bet} ({b.probability_pct}%, {b.confidence_label}) | {b.reasoning[:60]}")

    print("\n4. Checking Telegram formatting...")
    chunks = bot_module._format_recommendations(recs, 20, model_used, fb_used, note_20)
    print(f"   Generated {len(chunks)} message chunks")
    assert len(chunks) >= 1
    assert "Откуда взята информация:" in chunks[0]
    assert "Проходимые варианты ставок" in chunks[0]
    print("   Sample chunk preview:\n", chunks[0][:350])

    print("\nALL ENHANCED TESTS PASSED!")


if __name__ == "__main__":
    asyncio.run(run_tests())
