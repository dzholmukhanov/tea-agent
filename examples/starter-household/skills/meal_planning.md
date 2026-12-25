# Weekly Household Meal Planning & Grocery Workflow

Use this Living Skill when asked to build a 1-week meal plan and consolidated shopping list.

## Step 1 — Check the Shared Schedule

1. Review the upcoming 7 days on the shared calendar (`calendar.list_events`) to spot late evenings, travel days, or guests.
2. Assign quick 20-minute meals or planned leftovers to busy evenings, and reserve longer recipes for quieter days.

## Step 2 — Draft the 7-Day Meal Plan

- Plan 7 dinners plus simple breakfast and lunch staples.
- Aim for balanced variety across proteins, legumes, grains, and vegetables.
- Reuse fresh perishable ingredients (herbs, leafy greens, root vegetables) across at least two meals to minimize food waste.
- Present the draft plan cleanly by day (`Day 1` through `Day 7`) and ask if the household wants any swaps before finalizing the grocery list.

## Step 3 — Build & Group the Grocery List

1. Aggregate ingredients across all approved recipes and combine duplicate quantities.
2. Separate pantry check items (oil, salt, dry spices, staple grains) from items to buy so household members can cross off what is already in stock.
3. Group items by store using `grocery_store_mapping.yaml` (for example: `example-grocer`, `local-market`, and `neighborhood-pharmacy`).

## Step 4 — Optional Cart Preparation (HITL Required)

- If the opt-in `cart-worker` sandbox is enabled and a store has a configured recipe (such as `example-grocer`), present the final structured item list and wait for explicit human approval (`[Approve]` / `[Reject]`) before invoking the cart tool.
- Never attempt checkout or request payment details; return the prepared checkout URL for the user to review and complete manually.
