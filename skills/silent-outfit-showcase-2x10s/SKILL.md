---
name: silent-outfit-showcase-2x10s
description: Tạo 2 cảnh video × 10s (tổng 20s), không thoại, chỉ tập trung mặc/mang đúng đồ theo ảnh sản phẩm gửi vào cho TikTok Shop, Reels, Shorts. Hỗ trợ phong thái lịch lãm, không hài (mặc định cho lookbook thời trang TikTok), nhân vật @male hoặc nhân vật theo yêu cầu, và xuất riêng cho TikTok khi được yêu cầu.
---
# SKILL: Silent Outfit Showcase 2x10s

## Summary

Create a 2-scene silent video script and Veo/Flow prompt set (10 seconds per scene, ~20 seconds total) that showcases only the exact garment or item from the user's reference image with zero spoken dialogue, defaulting to a calm, refined, non-comedic lookbook style for `@male` tailored for TikTok without policy-sensitive phrasing.

## When to Use

- The user provides a product or outfit image and asks for 2 scenes of 10 seconds each.
- The user wants the model or character (`@male` by default unless another character is requested) to wear or carry only the item shown in the uploaded image without talking.
- The user wants silent lookbook or product showcase prompts for TikTok Shop without comedy, slapstick, or YouTube outro lines unless explicitly requested.

## Steps

1. **Identify the exact garment or product** from the reference image, including cut, color, pleats, fabric texture, and styling details, overriding any previous default outfit.
2. **Set tone & character**:
   - Default to a dignified, composed, non-comedic tone (calm, composed, polite, refined expression).
   - Default character handle is `@male` unless the user specifies another character/model.
   - Avoid sensitive ethnicity/region labels or heavy negation words like `NO`.
3. **Structure 2 scenes (8s or 10s each)** (`Scene 1` and `Scene 2`) with no spoken lines, following the selected style cleanly so the user can copy each scene directly into Flow or Veo:
   - **Lookbook style (default)**:
     - **Scene 1**: Opening steady steps and smooth pivot in a bright outdoor courtyard / sunlit hallway highlighting silhouette, fabric texture, and drape.
     - **Scene 2**: Continuation angle shift and calm upright closing stance facing the camera.
   - **TikTok Hand-Dance style (`dance` — standing indoor upper-body hand choreography)**:
     - **Camera & Setting**: `Vertical 9:16 static eye-level medium shot from head to mid-thigh in a softly lit modern apartment entryway with warm indoor lighting, cream wall panels and a wooden door behind.` Subject stays centered in place facing the camera the whole time with a sweet, playful, confident smile and subtle hip/shoulder groove.
     - **Scene 1 (Part 1 — Chest-Level Hand Groove)**:
       - `[0s-half]`: Gentle hip sway and shoulder groove in place; rhythmic TikTok hand-dance at chest height—playful curled-wrist / cat-paw gestures, alternating one raised open palm and one curled hand across the chest with soft head tilts.
       - `[half-dur]`: Crisp rhythmic palm-to-fist tap, smooth forearm crossover across the chest, opening both arms outward with relaxed dropping wrists, then a playful hand swipe near the chin with a light hip bounce.
     - **Scene 2 (Part 2 — Continuation & Outfit-Pointing Finale)**:
       - `[0s-half]`: Seamless continuation in the exact same spot; playful two-finger point near the shoulder, sweeping one open hand side-to-side with rhythmic finger-pointing gestures and gentle head tilts, then rolling shoulders and elbows outward with a subtle hip sway.
       - `[half-dur]`: Pressing both open palms gently downward in front of the waist, rolling hands over each other in a smooth wrist-spin, opening both arms wide with playful open palms, then pointing both index fingers inward toward the outfit and finishing with a sweet hand-framing pose near the cheek and a bright smile.
4. **Write each prompt crisp in English (55–85 words) following the proven Veo-safe template** (avoiding public-figure/celebrity policy blocks and audio errors):
   - NEVER include brand names/logos from screenshots, or words like `model`, `fashion model`, `celebrity`, `influencer`, or face descriptions of the person in the product photo. Anchor identity strictly to `@male` / `@female` and take ONLY the garment from the uploaded product images.
   - Proven passing structure (Lookbook):
     `Vertical 9:16 fashion lookbook shot in a bright outdoor courtyard with stone pavement and green plants, keeping the exact same @male and the <exact garment color/cut/details> from the uploaded product images. [0s-4s]: @male takes steady steps forward and pivots smoothly to show the balanced silhouette and natural fabric movement of the <garment>. [4s-8s]: @male pauses in a neat upright stance facing the camera with a calm, composed expression. Clean image, no text, no watermarks.`
   - Proven passing structure (TikTok Hand-Dance — Scene 1):
     `Vertical 9:16 static eye-level medium shot from head to mid-thigh in a softly lit modern apartment entryway with warm indoor lighting, cream wall panels and a wooden door behind. @female wears the exact <garment color/cut/details> from the uploaded product images, standing centered facing the camera with a playful confident smile. [0s-4s]: @female sways hips gently in place, doing rhythmic TikTok hand-dance moves at chest height with curled-wrist gestures and alternating raised open palm and curled hand with soft head tilts. [4s-8s]: @female taps palm to fist cleanly, crosses forearms smoothly across the chest, opens both arms outward with relaxed wrists, and sweeps one hand playfully near the chin with a light hip bounce. Natural indoor lighting, smooth fabric motion, clean image, no text, no watermarks.`
   - Proven passing structure (TikTok Hand-Dance — Scene 2):
     `Vertical 9:16 static eye-level medium shot from head to mid-thigh in the same softly lit modern apartment entryway, continuing smoothly from Scene 1. @female wears the exact same <garment> from the uploaded product images, staying centered facing the camera with a bright playful smile. [0s-4s]: @female points two fingers playfully near the shoulder, sweeps one open hand side-to-side with rhythmic pointing gestures and gentle head tilts, then rolls shoulders and elbows outward with a subtle hip sway. [4s-8s]: @female presses both open palms downward at waist level, rolls hands in a smooth wrist-spin, opens both arms wide, points both index fingers inward toward the outfit, and finishes with a sweet hand-framing pose near the cheek. Natural indoor lighting, smooth fabric motion, clean image, no text, no watermarks.`
5. **Output concise Vietnamese for TikTok** covering:
   - The 2-scene plan,
   - The two 10-second prompts inside copyable code blocks,
   - A TikTok caption,
   - Relevant hashtags,
   - A TikTok comment hook.

## Gotchas

- **Audio-safe rule (CRITICAL — prevent Flow/Veo audio errors)**:
  - When silent (default): **NEVER** include any audio/speech keywords such as `sound`, `words`, `natural ambient sound only`, `no spoken words`, `no spoken English`, `audio`, `voice`, `speech`, `dialogue`, or `music` — Flow/Veo's audio generator often stalls or errors when encountering `sound` / `words`. Describe only visual motion and end cleanly with `Clean image, no text, no watermarks.`
  - Whenever spoken dialogue or voiceover (lồng tiếng) is explicitly requested by the user, ALL spoken lines MUST be natural **Vietnamese** and the prompt MUST state `Vietnamese language dialogue`.
- Avoid background music, slapstick comedy, or wild laughter unless explicitly requested.
- Avoid YouTube outro lines when the user asks for TikTok only.
- Avoid ethnicity/region terms or rigid `NO` phrasing that can trigger safety filters.
- Avoid letting the model revert to unrelated default outfits or add on-screen text, size charts, or watermarks from reference screenshots.
- Keep the exact garment color and cut faithful to the uploaded product image.

## Example Output (Continuity Scene 2 — Female Lookbook / TikTok Shop)

Dựa theo nhịp chuyển động nối tiếp từ clip `video_1.mp4` (vừa ghép trái tim bằng tay, vẫy tay rồi đưa tay lên đỉnh đầu làm mái che) và giữ nguyên bộ trang phục áo cardigan dệt kim màu be viền bèo nhún cùng chân váy denim dài, mũ nồi sáng màu và túi xách tối màu cho nhân vật nữ:

### Cảnh 2 (10s)

```text
Vertical 9:16 eye-level full-length shot in the bright minimalist room with soft natural sunlight shadows on the floor and clean neutral walls from video_1.mp4. The same young woman with long wavy dark brown hair, wearing the exact beige ribbed knit button-down cardigan with ruffled trim, light blue long denim skirt, cream beret, and dark woven shoulder bag from IMG_3671.png, IMG_3670.png, and video_1.mp4, continues her smooth rhythmic dance routine with a bright, cheerful smile. [0s-4s]: She lowers her hands from overhead smoothly, brings both hands near her chest and cheeks in a playful rhythm while bouncing lightly on her feet. [4s-8s]: She steps slightly side to side, waves one hand gracefully, and raises both hands near her face and chin in a cute framing pose with natural knit and skirt movement. [8s-10s]: She finishes with a gentle rhythm sway and warm, bright smile facing the camera. Natural indoor daylight, smooth frame-to-frame consistency, realistic fabric motion, no text, no subtitles, no watermarks.
```

### Caption & Hashtag TikTok

```text
Áo cardigan len tăm màu be viền bèo nhún lên dáng nhẹ nhàng, diện đi chơi hay quay clip đều xinh hết nấc.

#cardiganlen #phoidonu #thoitrangnu #dotetnu #tiktokshop
```

### Câu mồi comment TikTok

```text
Mẫu áo cardigan be viền bèo này phối chân váy jean hay quần ống rộng hợp hơn nhỉ? Bình luận chiều cao cân nặng để mình tư vấn size chuẩn cho nhé!
```
