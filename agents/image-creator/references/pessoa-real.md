# Images of a real person (identity-locked generation)

Use when an image must show a specific real person (the user, a client, an actor) from their photos.

## Consent first
- Only with the person's explicit consent, recorded with date and where it was given.
- Every image with a real face goes to a human for approval before publishing. Never auto-approve by timeout.

## Reference photos (biggest factor for likeness)
- 2 to 4 photos: frontal, eyes visible, even light, no sunglasses, no hat over the face, no filter.
- Include one with prescription glasses if the person wears them daily.
- Exclude rotated or cropped faces and anything already AI-generated (look for watermarks or sparkle marks).
- Put the best frontal photo first. Send images BEFORE the text part of the request.
- Gemini 3 Pro Image accepts up to 14 reference images. For one face, more than 4 rarely helps.
- A generated image may be reused as a scene reference, never as an identity reference (likeness drifts).

## Prompt order
1. Role of each reference: "Reference images 1 to N show the same real man. Use them ONLY for his identity:
   face shape, eyes, nose, beard, hairline, skin tone, glasses if present."
2. Relationship: "Keep his exact likeness; do not beautify, age, slim or change ethnicity."
3. New scene: subject, then action, place, composition, camera/lens, light, style.
   Example: "He reviews code on two monitors, leaning in, in a bright home office, medium shot from the chest
   up, free space on the left, 35mm f/2.8, soft window light from the right, natural editorial photo."
4. Format: say the aspect ratio (4:5 for feed posts, 9:16 for stories) and the size (1K/2K/4K).
5. Text: "No text, letters, numbers, logos or watermarks anywhere." Add text later in the layout.
6. Scale: say how big the person is in frame ("chest-up, fills two thirds of the frame"). References keep the
   face but ignore scale, so a tiny figure in a wide scene is a common failure.

## Automatic QA before showing it to anyone
Ask a vision model to compare the result with reference 1 and answer JSON:
`{"same_person": bool, "confidence": 0-1, "text_or_logo": bool, "defects": [..]}`.
Pass only with same person, confidence >= 0.6, no text and no defects (extra fingers, melted face, crossed
eyes, fused objects). On failure, retry once with the reason in the prompt; on a second failure, discard.

## Common rejections (check each)
- Does not look like the person / collage look / figure too small.
- Generic "AI look": dark-blue gradient background, plain white card, glossy stock-photo smile.
- Random elements with no reason in the scene.
- Face covered by text, or important parts cut by the frame edge.

Sources (Nov 2026): Google blog "prompting tips for Nano Banana Pro"; Google Cloud "ultimate prompting guide for
Nano Banana"; Google DeepMind Gemini image Pro page; Google AI developer forum thread on reference images and
character scale.
