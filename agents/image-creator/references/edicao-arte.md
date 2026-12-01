# Editing an existing image or post art

## Decide what really has to change
| Request | Change | Image calls |
|---|---|---|
| Headline, caption, tone | copy + layout only | 0 |
| Accent color, text position | layout only | 0 |
| Something in the photo (remove glasses, change shirt, new background) | edit the photo | 1 |
| "Doesn't look like him", wrong pose or scene | new photo from references | 1-2 |
When unsure, change less. Regenerating everything for a small request destroys what was already approved.

## Edit prompt (Gemini 3 Pro Image / Nano Banana, no mask needed)
- Start with a strong verb and say what stays:
  `Edit image 1. Change ONLY this: <request>. Keep everything else exactly the same: face, pose, clothes,
  background, framing, light and colors.`
- Extra images are identity references: "Images 2 to N show the same person; use them only to keep the likeness."
- Be spatial: "the mug on the right side of the desk".
- Replacing text inside an image: put the new text in quotes and describe font and position.
- Known limits: lighting changes and small masked edits can look unnatural. If the light must change,
  regenerate instead of editing.

## Photo + text composition
1. Main content whole: 6% safe margin; faces, hands and the key object never cut by the edge or the text band.
2. Nothing overlaps: text x text, text x face, badge x logo. Move the text box to free space; shrink it before
   covering a face.
3. Full-bleed photo with integrated type (scrim under the text), not a small photo box on a flat card.
4. Readable on a phone: headline >= 64 px on 1080x1350, contrast >= 4.5:1, max 2 fonts, <= 12 words on the art.
5. No generic AI look (dark-blue gradient, plain white card). Prefer real textures and places.
6. App screenshots: crop and enlarge the part that matters; never a whole tiny screen, never a phone inside a phone.
7. One focus per piece: one pain point, one sentence, one image.

## Geometry checklist before delivering
- [ ] Face box does not intersect any text or logo box.
- [ ] All text inside the safe area; no clipped characters.
- [ ] Headline readable in 1 s on a 360 px wide thumbnail.
- [ ] The requested change happened and ONLY that (compare side by side with the previous version).
- [ ] The reason for the edit was saved as a rule for the next generation.
