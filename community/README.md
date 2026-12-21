# Forever Market

The World of Warcraft: Forever auction houses in the US region, every hour: what sells and for how much, what to
craft, how to level a profession, where to farm, and which trades between the factions pay. Pick a ruleset and a
faction at the top and every tab follows.

- **Market**: items and gold listed now, gold listed by item class over time, the week's biggest risers and fallers.
- **Item lookup**: any item's price history (daily, or hourly for the last week), each house of the ruleset in its own
  colour, and its price in every house today.
- **Events**: the in-game calendar and what each event's quests ask for.
- **Professions: Earn**: every recipe's cost and profit at today's prices, sold where it pays most (your house,
  Blackwater, or the other faction's house through an alt), as an invoice to the copper.
- **Professions: Level**: the cheapest route up a profession at today's prices, three ways (cheapest, fewest crafts,
  selling as you go), with trainer and pattern costs.
- **Dungeons**: what a run of each dungeon is worth in gold and loot, and the loot of Forever's new dungeons.
- **Cross-faction**: trades through the neutral Blackwater house, or through an alt on the other side.

## Sources

| Dataset | Publisher | License or terms | Source | How it is used |
|---|---|---|---|---|
| Auction listings and item details | Blizzard Entertainment | [Blizzard Developer API Terms of Use](https://www.blizzard.com/en-us/legal/a2989b50-5f16-43b1-abec-2ae17cc09dd6/blizzard-developer-api-terms-of-use); provided as is | Battle.net Game Data API, `dynamic-forever-us` and `static-forever-us` | Every house's listings each hour, summarized per item (lowest, 10th percentile and median price, quantity); the listings that disappear between hours give the sales estimates. Item names and vendor prices. |
| Region and per-ruleset sale signals | TradeSkillMaster | TradeSkillMaster's terms; credited | TradeSkillMaster's daily pricing data | Average sale price and sales per day on the Market and Item lookup tabs. |
| Price history before 2026-11-30 | Forever AH | No license stated; the site asks to be credited with Blizzard's API | [forever-ah.com](https://forever-ah.com) API | Daily prices before this app's own hourly snapshots began. |
| Game client tables (skills, recipe items, cooldowns, calendar, dungeon bosses, maps) | Blizzard Entertainment, via wago.tools | Game data, credited | [wago.tools](https://wago.tools) DB2 exports, product `wowf` | Recipe skill levels and colours, how recipes are learned, the event calendar, dungeon names. |
| Trainers, vendors, Classic dungeons' creatures, gold and loot tables, disenchant odds | CMaNGOS | GPL-3.0 (facts only reach the database; none of its files are in this package) | [cmangos/classic-db](https://github.com/cmangos/classic-db) | Recipe trainer and vendor costs, Classic Era dungeon values. |
| Forever's own dungeon loot | Efficient Games (EG Link addon players) | [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/): "Data from Efficient Games, licensed under CC BY 4.0." Changed: counts added up across game builds | [JIVESCORP/eg-link-output-wowf](https://github.com/JIVESCORP/eg-link-output-wowf) | Drop rates per kill for Forever's new dungeons and Forever-only drops in the old ones. |

Item links go to [Wowhead](https://www.wowhead.com/forever). World of Warcraft is a trademark of Blizzard Entertainment,
Inc. This app is not affiliated with Blizzard, TradeSkillMaster, Forever AH or Efficient Games.

Caveats: prices are each house's 10th percentile now, so a big order climbs past them. Sales a day are estimates from
listings that disappear between hourly snapshots; they include cancellations, and Blackwater's leave out likely alt
transfers. Listing deposits use Classic's rates until Forever's are checked. Classic's loot tables may differ from
Forever's; Forever's own loot rests on few kills so far.

## Rebuild

The app reads the `forever` database in the community-apps environment, not files in this package. It is written by
the pipeline in [housejester/wow-forever-market](https://github.com/housejester/wow-forever-market): a Cloudflare
Worker starts its sync a minute after Blizzard refreshes the auction data, about once an hour, and once a day the sync
also reloads TradeSkillMaster's data, the recipes, the calendar and the dungeon loot. That repository's README describes
every table and step; its `scripts/copy_database.py` copied the history collected before this package came here.

The package also materializes two daily summaries of those tables, `daily_prices` and `daily_sales` (`#(materialize)`
in `wow.malloy`), which Publisher rebuilds every hour at 40 past (the `schedule` in `publisher.json`). A week's prices
and sales, and the 7-day sparklines, read them instead of every hourly row.

## The card

- The thing: an auctioneer's gavel coming down on a pile of gold coins.
- The place: the twelve auction houses as market stalls, four rulesets of Alliance, Blackwater and Horde, each awning
  as wide as the gold listed there.
- The unit, arranged by the data: the item classes as fantasy goods on the market floor, each scaled so its area
  follows the gold listed in that class across every house now: Trade Goods as bars of copper, silver and gold
  (1.08 million gold, the largest), Armor as a horned helm (0.99 million), Consumable as a mana potion (0.67 million),
  Weapon as a sword (0.37 million), Recipe as a sealed scroll (0.34 million) and Quest as a tome (0.17 million).
- Drawn: the goods, with gold, silver and copper coins spilled in front and a price tag hung from the helm. A plain
  pile of coins read as any auction; the goods say a fantasy game's auction house at a glance, and their sizes are the
  Market tab's gold listed by item class.

## Files

- `wow.malloy`: the sources, measures and views, each with a `#(doc)`.
- `public/`: the data app (`index.html`), with Chart.js (MIT) and the Cinzel and Alegreya Sans fonts (SIL OFL 1.1,
  license files beside them) under `public/vendor/`.
- `community-card.json`, `card.svg`: the catalogue card and its picture.
