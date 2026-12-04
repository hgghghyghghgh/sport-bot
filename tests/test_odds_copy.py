import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ai_analyzer import AIAnalyzer, build_coupons
from config import settings
from sources.aggregator import SportsAggregator
import bot as bot_module


async def run_tests() -> None:
    print("1. Collecting 4 matches...")
    agg = SportsAggregator()
    events_20, note_20 = await agg.collect_matches(window_minutes=20, desired_count=4)
    assert len(events_20) == 4, f"Expected 4 matches, got {len(events_20)}"

    print("2. Testing AI analysis with strict 1.20..1.80 odds & up to 6 events per match...")
    analyzer = AIAnalyzer()
    recs, model_used, fb_used = await analyzer.analyze_matches(events_20)
    assert len(recs) == 4

    for r in recs:
        print(f"\nMatch: {r.match.title}")
        print(f"Events count: {len(r.bets)}")
        assert 3 <= len(r.bets) <= 6, f"Expected 3..6 events, got {len(r.bets)}"
        for b in r.bets:
            val = float(b.odds)
            print(f"  - {b.bet} | Кэф {b.odds} | {b.probability_pct}% | {b.reasoning[:50]}")
            assert settings.min_odds <= val <= settings.max_odds, (
                f"Odds {val} out of strict range [{settings.min_odds}, {settings.max_odds}]"
            )

    print("\n3. Testing coupon generation...")
    super_coupon, full_coupon = build_coupons(recs)
    print(f"Super coupon: {super_coupon.title} | legs={len(super_coupon.legs)} | total_odds={super_coupon.total_odds:.2f} | prob={super_coupon.combined_probability_pct}%")
    print(f"Full coupon:  {full_coupon.title} | legs={len(full_coupon.legs)} | total_odds={full_coupon.total_odds:.2f} | avg_prob={full_coupon.combined_probability_pct}%")
    assert len(super_coupon.legs) >= 1
    assert settings.min_odds <= super_coupon.total_odds <= settings.max_odds, (
        f"Super coupon total_odds {super_coupon.total_odds} out of 1.20..1.80!"
    )
    assert len(full_coupon.legs) == 4

    print("\n4. Testing Telegram HTML formatting (coupons, odds, tap-to-copy)...")
    chunks = bot_module._format_recommendations(recs, 20, model_used, fb_used, note_20)
    assert len(chunks) >= 1
    full_text = "\n".join(chunks)
    assert "<code>" in full_text and "</code>" in full_text
    assert "Супер-надёжный купон" in full_text
    assert "Полный купон" in full_text
    assert "Кэф " in full_text
    print("Preview:\n", chunks[0][:750])

    print("\nALL COUPON 1.20-1.80 TESTS PASSED!")


if __name__ == "__main__":
    asyncio.run(run_tests())
