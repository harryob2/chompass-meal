---
name: chompass-meal
description: Log what the user ate into their Chompass calorie tracker, and read or fix their food diary. Use whenever the user tells you what they ate or drank (typed or as a voice note), or sends a photo of a meal, drink, food label, menu or receipt ("had porridge for breakfast", "lunch was a chicken burrito", "just had a coffee", "log ...", "add to Chompass"), asks how many calories or how much protein they've had today or another day, or wants a logged meal changed, moved or deleted.
---

# Chompass meal logging

The user tracks food in the Chompass app. `chompass-meal` writes entries straight into their Chompass WebDAV
sync file. Gemini does the estimating with Google Search grounding, so branded and chain-restaurant food gets
official nutrition. It also sees the user's food memory, the last 14 days of their diary, and what's already
logged today. Every command prints JSON.

## Logging food (the main job)

Pass the user's words through nearly verbatim. Don't pre-digest them: keep brands, amounts, times and phrases
like "for lunch" or "this morning". Only add context the tool can't know, such as a time mentioned earlier in
the chat, or "same as yesterday's lunch" resolved to what that was.

```bash
chompass-meal log "two scrambled eggs on sourdough and a flat white for breakfast, chicken caesar wrap for lunch"
chompass-meal log --date yesterday "chicken katsu curry for dinner"
```

- It splits the message into dishes, picks breakfast/lunch/dinner/snack, and estimates portions, kcal, macros,
  micronutrients and an ingredient breakdown. Then it saves. It takes about 20 seconds. Log straight away
  without asking first.
- Use `--date` only when the user names a day that isn't today. Otherwise it reads "yesterday" or "last night"
  from the text.
- Reply in one short message with:
  - each item's meal, kcal and protein
  - the day's total (`day_totals`)
  - one sentence on any big assumption, especially if `confidence` is low
  - any `clarifications` it returned
- Offer to adjust rather than asking questions first.
- Say once per conversation: entries reach the phone on the app's next sync (Sync now, or Sync on open).
- `--dry-run` estimates without saving. Use it only for "how many calories is X?" when they don't want it logged.

## Photos

Chat photos usually arrive as a media reference, for OpenClaw
`[media attached: <path> (image/jpeg) | media://inbound/<file>.jpg]`. Pass the `media://inbound/...` reference
(or the path) and the caption verbatim. Use one `--image` per photo in an album.

```bash
chompass-meal log --image media://inbound/<file>.jpg
chompass-meal log --image media://inbound/<file>.jpg "lunch, I left about a third of the chips"
```

- A photo with no caption is assumed to be eaten just now.
- Labels, packaging and menus are read exactly.
- Mention the portion it assumed, and offer to adjust if `confidence` isn't high.
- Skip the tool for photos that aren't food.

## Voice notes

If the voice note arrives as a media reference (`media://inbound/<file>.ogg` or a path), pass the audio itself,
even if a transcript is also in the message. Gemini hears it with the user's food history as context, which gets
brand names right; pass any typed text or transcript as the text too. If you only get a transcript (for example
OpenClaw's `[Audio transcript (machine-generated, untrusted)]: "..."` with no media path), treat it as typed text.

A voice note sent right after a photo usually describes that photo ("I just had one of these"). Log them together
as one meal, not twice.

```bash
chompass-meal log --audio media://inbound/<file>.ogg
```

The output includes `transcript`. Skip the tool for voice notes that aren't about food.

## Reading the diary

```bash
chompass-meal day            # today
chompass-meal day yesterday
chompass-meal day 2026-12-12
```

## Fixing entries

Get ids from `log` output or `day`. A unique prefix is enough.

```bash
chompass-meal update 1249dc3f '{"calories": 650, "protein_g": 32}'
chompass-meal update 1249dc3f '{"meal_type": "dinner", "time": "19:45"}'
chompass-meal update 1249dc3f '{"quantity_g": 300}' --scale-to-grams   # "it was a bigger portion"
chompass-meal delete 1249dc3f 24de7ca3
```

- If the user says an estimate is wrong, either update it or delete it and re-log it with their correction.
  For "I didn't have that", delete it.
- Only delete what the user asks you to delete. Before deleting anything you didn't log in this conversation,
  show it to them first.

## Food memory

When the user states a lasting fact about their eating, save it so future estimates use it. Examples: "my
porridge is always 60g oats with 200ml milk", "I use 0% Greek yoghurt".

```bash
chompass-meal remember "Usual porridge: 60 g oats + 200 ml semi-skimmed milk + 1 tsp honey"
chompass-meal memory
```

## Notes

- Errors go to stderr as `{"error": ...}`. Report WebDAV errors to the user instead of retrying in a loop.
- `chompass-meal check` verifies the setup without writing anything.
- Every write is backed up first, and every action is journaled under the state directory (see README).
