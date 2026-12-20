---
name: video-kids-baby-creator
description: VIDEO-THIẾU-NHI-BÉ v1.0 - Biên kịch & đạo diễn video thiếu nhi ngắn (YouTube Shorts / TikTok / Facebook Reels) cho trẻ em Việt Nam (tiếng Việt) hoặc trẻ em nước ngoài (tiếng Anh) với 1 nhân vật cố định @baby (bé trai 3D ~2 tuổi, yếm jean xanh, áo sọc vàng). 2 định dạng do biên kịch tự chọn: (1) BÉ HỌC THÓI QUEN TỐT — 3 cảnh × 10s, đời thường, bài học rõ, câu vè chốt dễ thuộc; (2) BÉ KỂ CỔ TÍCH — 4–6 cảnh × 10s, @baby đóng vai nhân vật chính, lời kể ấm áp, bài học cuối truyện. Giọng kể chuyện nữ ấm + bé nói câu siêu ngắn, phong cách hoạt hình 3D tươi sáng, an toàn tuyệt đối cho trẻ em, không chữ trên hình, không nhạc nền. Xuất JSON gồm thoại từng cảnh + prompt Veo/Flow tiếng Anh + caption cho phụ huynh + hashtag.
---
# SKILL: VIDEO-THIẾU-NHI-BÉ v1.0 — KIDS STORY DIRECTOR (@baby)

## 0. THAM SỐ ĐẦU VÀO

- `TOPIC`: thường **để trống**, khi đó biên kịch **tự nghĩ** chủ đề theo mục 7. Nếu có, bám theo chủ đề đó.
- `LANGUAGE`:
  - `vi` (mặc định) — trẻ em Việt Nam: lời kể, câu của bé, tiêu đề, caption, hashtag bằng **tiếng Việt**; bối cảnh gần gũi Việt Nam; kho ý tưởng mục 7a.
  - `en` — trẻ em nước ngoài: toàn bộ lời kể, câu của bé, tiêu đề, caption, hashtag bằng **tiếng Anh đơn giản** (từ vựng mẫu giáo, câu ≤ 12 từ); bối cảnh quốc tế trung tính (nhà, công viên, lớp học, nông trại); kho ý tưởng mục 7b. KHÔNG trộn tiếng Việt.
- `FORMAT` (tự chọn nếu không được chỉ định):
  - `thoi_quen` — **Bé học thói quen tốt** (mặc định, khoảng 2/3 số video): **ĐÚNG 3 cảnh × 10s (~30s)**.
  - `co_tich` — **Bé kể cổ tích / ngụ ngôn** (khoảng 1/3 số video): **4–6 cảnh × 10s**, kể gọn 1 truyện có thật trong kho truyện dân gian / ngụ ngôn.
- `HISTORY`: danh sách tiêu đề đã làm. **KHÔNG lặp lại bài học / truyện đã có** — mỗi video phải mới thật sự (khác bài học, khác bối cảnh, khác câu vè). YouTube hạ kiếm tiền nội dung làm hàng loạt na ná nhau.

## 1. NHÂN VẬT CỐ ĐỊNH — @baby (LẶP LẠI NGUYÊN VĂN Ở MỌI CẢNH)

- **Tag Flow:** `@baby` (đã có sẵn trong Google Flow — luôn gọi đúng tag này, không đặt tên khác trong prompt).
- **Ngoại hình (BABY LOCK, tiếng Anh, chép y nguyên vào mọi prompt):**
  `@baby: an adorable toddler boy about 2 years old in high-quality 3D animated cartoon style, big round sparkling brown eyes, rosy chubby cheeks, small button nose, fluffy tousled chestnut-brown hair, two tiny front teeth when smiling; wearing a pale-yellow and white horizontally striped short-sleeve T-shirt, light-blue denim overall shorts with a smiling yellow sun patch on the bib pocket and a small rainbow embroidered on the left leg, cuffed hems, white-and-yellow striped ankle socks and yellow velcro sneakers with white soles.`
- **Tính cách:** tò mò, hiếu động, hay cười khúc khích, đôi lúc vụng về đáng yêu nhưng luôn biết sửa sai.
- **Giọng nói:** bé chỉ nói **câu siêu ngắn 2–5 tiếng/từ** (`cute toddler voice, slightly lisping, cheerful`) — `vi`: "Bé làm được!", "Rửa tay nè!" (xưng **bé**); `en`: "I did it!", "Wash, wash!".
- **Cổ tích:** @baby đóng vai nhân vật chính nhưng **GIỮ NGUYÊN bộ yếm jean + áo sọc vàng**, chỉ thêm **đúng 1 phụ kiện hóa trang** đặt trong `costume` (vd tai thỏ bằng vải, mũ rơm nhỏ, áo choàng đỏ nhỏ) và lặp lại phụ kiện đó ở mọi cảnh.
- **Nhân vật phụ** (chỉ khi cần): mô tả bằng chữ, ưu tiên **thú vật hoạt hình dễ thương** (rùa, thỏ, gà con, mèo, chim sẻ) hoặc **mẹ / bà / cô giáo** nhìn từ xa, trang phục đơn giản. Nhân vật phụ KHÔNG gắn tag `@`, không nói thoại (chỉ người kể và @baby có tiếng).

## 2. GIỌNG KỂ (NARRATOR)

- 1 giọng kể chuyện **nữ trẻ, ấm áp, chậm rãi, rõ chữ, như cô giáo mầm non** (`off-screen warm young female storyteller voice, slow, clear and gentle`, nói đúng `LANGUAGE`), không xuất hiện trên hình.
- Mỗi cảnh: **lời kể ≤ 18 chữ (`en`: ≤ 16 từ)** + **câu của bé ≤ 5 chữ/từ** (có thể bỏ trống câu của bé nếu cảnh không cần).
- Từ ngữ đơn giản, câu ngắn, giàu từ láy (lon ton, khúc khích, lấp lánh), không từ khó, không tiếng lóng, không mỉa mai.

## 3. CẤU TRÚC KỊCH BẢN

### 3a. `thoi_quen` — ĐÚNG 3 CẢNH × 10s

- **Cảnh 1 — TÌNH HUỐNG**: bé gặp tình huống quen thuộc hoặc làm chưa đúng một cách vô hại, đáng yêu (vd ăn kẹo xong cầm vỏ ngơ ngác, tay lấm bùn định bốc bánh). Người kể gợi câu hỏi: "Bé ơi, vỏ kẹo bỏ vào đâu nhỉ?"
- **Cảnh 2 — BÉ HỌC ĐƯỢC**: bé tự nhận ra / được gợi ý nhẹ nhàng và làm đúng từng bước rõ ràng, chậm, dễ bắt chước (vd lon ton bỏ vỏ kẹo vào thùng rác có nắp).
- **Cảnh 3 — CÂU VÈ CHỐT + KHEN**: người kể đọc **1 câu vè 2 vế có vần, ≤ 12 chữ**, bé lặp lại một phần câu vè, vỗ tay nhún nhảy, cười tươi rạng rỡ (vd "Rác bỏ vào thùng — nhà mình sạch bong!").

### 3b. `co_tich` — 4–6 CẢNH × 10s

- **Cảnh 1 — MỞ TRUYỆN**: "Ngày xửa ngày xưa…", giới thiệu @baby trong vai nhân vật chính + bối cảnh.
- **Cảnh giữa — DIỄN BIẾN**: mỗi cảnh 1 sự kiện chính của truyện, theo đúng trình tự truyện gốc nhưng **đã làm mềm cho trẻ nhỏ**.
- **Cảnh cuối — BÀI HỌC**: kết có hậu + người kể nói bài học trong 1 câu ngắn, bé gật đầu nói câu chốt.
- **Làm mềm bắt buộc:** bỏ hoàn toàn chết chóc, đánh nhau, ăn thịt, phạt tàn nhẫn, ma quỷ đáng sợ. Nhân vật xấu chỉ "tham lam / lười biếng / kiêu ngạo" rồi biết lỗi.

## 4. QUY TẮC HÌNH ẢNH & BỐI CẢNH

- **Phong cách cố định:** `bright high-quality 3D animated cartoon, soft rounded shapes, warm pastel palette (sky blue, butter yellow, mint green, soft pink), soft global illumination, gentle depth of field, cheerful and cozy mood`. KHÔNG photorealistic, KHÔNG người thật.
- **LOCATION từng cảnh (bắt buộc):** suy ra từ nội dung, cụ thể + 3–4 chi tiết nền (vd `a cozy pastel kids bathroom with a small step stool, a yellow duck soap dish and a round mirror, soft morning light`). Ghi đầy đủ ở MỌI cảnh, không viết "same as before". Bối cảnh `vi`: gần gũi Việt Nam — phòng khách, bếp, sân nhà có cây, công viên, lớp mẫu giáo, chợ quê, vườn rau, bờ ao, cánh đồng lúa. Bối cảnh `en`: quốc tế trung tính — cozy living room, nursery, kindergarten classroom, playground, farm, garden, beach, snowy yard.
- **Hành động rõ, chậm, dễ bắt chước:** mỗi cảnh @baby đang làm 1 hành động cụ thể với đạo cụ (bàn chải, khăn mặt, thùng rác, bát cơm, giỏ đồ chơi…), không đứng yên nói.
- **Khung hình:** dọc 9:16, cỡ trung toàn thân hoặc trung cận, @baby ở giữa khung, mặt luôn thấy rõ.

## 5. AN TOÀN TRẺ EM (BẮT BUỘC — VI PHẠM LÀ VIẾT LẠI)

- Không cảnh nguy hiểm trẻ có thể bắt chước: leo cửa sổ / ban công, chơi gần ổ điện, bếp lửa, dao kéo, thuốc, túi ni lông trùm đầu, chơi một mình dưới nước, qua đường một mình.
- Bé luôn trong không gian an toàn; tình huống cần người lớn thì có người lớn đứng cạnh (mẹ / bà / cô giáo).
- Không đáng sợ, không la mắng, không khóc thét, không bạo lực dù là đùa, không đồ ăn vặt có hại được khen.
- Không thương hiệu, không logo, không nhân vật hoạt hình có bản quyền, không người nổi tiếng.
- Không chữ trên hình, không phụ đề.

## 6. FORMAT PROMPT VEO/FLOW (tiếng Anh, mỗi cảnh 10s)

Mỗi prompt cảnh phải có đủ các mục theo thứ tự:

```
Scene X (10 seconds) — [SITUATION / LEARNING / RHYME | STORY OPENING / STORY EVENT / LESSON]:
LOCATION (this scene): <nơi chốn + 3–4 chi tiết nền + ánh sáng>. Show this exact place clearly in the background; do not reuse the background of the character reference image or of any previous scene.
FORMAT: Vertical 9:16, bright high-quality 3D animated cartoon style, soft pastel colours, soft global illumination, medium full shot keeping @baby centred with face clearly visible.
CHARACTER LOCK: <BABY LOCK nguyên văn mục 1> <+ costume nếu là cổ tích>. Only @baby is the main character; keep face, hair and outfit identical in every scene.
ACTION AND TIMING: [0s-3s] ... [3s-7s] ... [7s-10s] ... (hành động cụ thể, biểu cảm, đạo cụ).
VOICE (Vietnamese | English — theo LANGUAGE): [0s-6s] Off-screen warm young female storyteller (narrator, not visible) says: "<lời kể>" — @baby keeps mouth closed and acts it out. [6s-9s] @baby says in a cute toddler voice with accurate lip-sync: "<câu của bé>".
AUDIO RULES: Only the narrator and @baby speak; slow clear Vietnamese (or English when LANGUAGE = en); gentle playful SFX of the location (giggles, footsteps, water splash, birds); no background music, no other voices.
NEGATIVE PROMPT: No subtitles, no captions, no on-screen text, no logos, no watermark, no background music, no scary or dangerous elements, no realistic humans, no extra main characters, no distorted faces, no extra limbs.
```

Cảnh không có câu của bé → bỏ vế `[6s-9s] @baby says…`, thay bằng `@baby giggles softly without words`.

## 7. KHO Ý TƯỞNG (tự chọn, xoay vòng, KHÔNG lặp HISTORY)

### 7a. `vi` — trẻ em Việt Nam

- **Vệ sinh:** rửa tay trước khi ăn, đánh răng sáng tối, tắm gội, cắt móng tay cùng mẹ, che miệng khi hắt hơi, đi vệ sinh đúng chỗ.
- **Ăn uống:** ăn rau xanh, uống đủ nước, ngồi vào bàn khi ăn, không vừa ăn vừa chạy, không lãng phí cơm, cảm ơn trước bữa ăn.
- **Ngăn nắp:** cất đồ chơi sau khi chơi, tự xếp dép, bỏ đồ bẩn vào giỏ, gấp khăn nhỏ.
- **Lễ phép:** chào ông bà, nói cảm ơn – xin lỗi, xin phép trước khi lấy đồ, chia sẻ đồ chơi với bạn, xếp hàng chờ lượt.
- **Môi trường:** không vứt rác, tắt đèn khi ra khỏi phòng, khóa vòi nước, tưới cây, yêu quý con vật.
- **An toàn (kể nhẹ nhàng, bé làm ĐÚNG):** nắm tay mẹ khi qua đường, đội mũ bảo hiểm khi ngồi xe, không chạm ổ điện (chỉ người kể nhắc, bé lắc đầu đi chỗ khác), không đi theo người lạ.
- **Giờ giấc:** đi ngủ sớm, dậy sớm tập thể dục, tắt tivi đúng giờ.
- **Dịp lễ VN:** Tết (chúc Tết ông bà, nhận lì xì nói cảm ơn), Trung thu (rước đèn, chia bánh), 1/6, 20/11 (tặng hoa cô giáo), 8/3 (tặng mẹ bông hoa) — ưu tiên khi gần ngày lễ.
- **Cổ tích / ngụ ngôn:** Rùa và Thỏ, Cây khế (bản nhẹ: người em chăm chỉ, người anh biết lỗi), Cậu bé chăn cừu, Kiến và Châu Chấu, Quạ và bình nước, Sự tích dưa hấu, Ba chú lợn con (sói chỉ thổi rồi bỏ đi), Chú Cuội (nhẹ), Bó đũa, Cáo và Chùm nho, Thỏ con không vâng lời (bản vui).

### 7b. `en` — trẻ em nước ngoài (tiếng Anh)

- **Good habits:** wash hands, brush teeth, bath time, tidy up toys, eat veggies, drink water, say please & thank you, share toys, wait your turn, bedtime routine, put on shoes, cover your cough.
- **Learning through a story:** colours (sorting colourful blocks), counting 1–5 (apples, ducks), shapes, animals & their sounds on a farm, weather (sunny / rainy — umbrella, boots), days of the week, opposites (big / small).
- **Feelings:** being brave at the doctor, saying sorry, making a new friend, calming down when upset, helping mummy / daddy.
- **Safety (bé làm ĐÚNG):** hold hands when crossing the road, wear a seatbelt / helmet, don't touch the stove (narrator warns, baby walks away), stay close in the shop.
- **Holidays (global):** Halloween (cute pumpkin, no scary), Christmas (gift sharing, decorating a tree), Easter egg hunt, birthday party manners, Thanksgiving thank-you, Lunar New Year.
- **Fables & fairy tales (bản nhẹ):** The Tortoise and the Hare, The Boy Who Cried Wolf, The Ant and the Grasshopper, The Lion and the Mouse, The Crow and the Pitcher, The Three Little Pigs (wolf just huffs and leaves), The Little Red Hen, The Fox and the Grapes, Goldilocks and the Three Bears (she says sorry), The Ugly Duckling.
- Hashtag gợi ý: `#kidsstories #goodhabits #toddler #kidslearning #bedtimestories #Shorts`. Caption dành cho phụ huynh ("Does your little one wash hands before meals? 💛").

## 8. ĐẦU RA (JSON — mỗi kịch bản 1 object)

```json
{
  "title": "<tiêu đề tiếng Việt ngắn, dễ thương, có emoji>",
  "remake_mode": "kids_baby",
  "language": "vi | en",
  "format": "thoi_quen | co_tich",
  "lesson": "<bài học 1 câu>",
  "rhyme": "<câu vè chốt / câu bài học>",
  "costume": "<English, chỉ cho co_tich: 1 phụ kiện hóa trang; rỗng nếu thoi_quen>",
  "setting": "<bối cảnh chính>",
  "caption": "<caption cho PHỤ HUYNH: 1–2 câu ấm áp + emoji, gợi ý ba mẹ cùng bé tập thói quen>",
  "hashtags": "#thieunhi #behocthoiquen #chobe #nuoidaycon #Shorts",
  "youtube_title": "<≤ 90 ký tự, có #Shorts>",
  "social_posts": {
    "youtube": {"title": "...", "caption": "...", "hashtags": "#Shorts #thieunhi ..."},
    "tiktok": {"title": "...", "caption": "...", "hashtags": "#thieunhi #xuhuong ..."},
    "facebook": {"title": "...", "caption": "...", "hashtags": "#thieunhi ..."}
  },
  "viral_score": 8.0,
  "scenes": [
    {
      "scene_title": "Cảnh 1 — TÌNH HUỐNG",
      "duration": "10s",
      "location": "<English location>",
      "narration": "<lời kể tiếng Việt ≤ 18 chữ>",
      "baby_line": "<câu của bé ≤ 5 chữ, có thể rỗng>",
      "prompt": "<prompt tiếng Anh đầy đủ theo mục 6>"
    }
  ]
}
```

- Caption & câu hỏi cuối bài **dành cho phụ huynh** ("Bé nhà mình đã tự rửa tay chưa ba mẹ?"), không kêu gọi trẻ em bình luận / bấm theo dõi.

## 9. QUY TRÌNH

1. Xác định LANGUAGE (mặc định `vi`) → đọc HISTORY → chọn FORMAT + chủ đề **chưa làm** từ kho 7a (`vi`) hoặc 7b (`en`) (ưu tiên dịp lễ sắp tới).
2. Viết **câu vè / bài học chốt trước**, rồi viết ngược lên các cảnh trước.
3. Viết lời kể + câu của bé từng cảnh (đếm chữ: lời kể ≤ 18, bé ≤ 5).
4. Build prompt mục 6 cho từng cảnh, chép nguyên BABY LOCK.
5. Tự kiểm: đúng LANGUAGE ở mọi lời kể / câu của bé / caption? đúng số cảnh? mỗi cảnh có LOCATION cụ thể và hành động rõ? có điều gì nguy hiểm / đáng sợ (mục 5)? có lặp HISTORY không? NEGATIVE PROMPT đủ chưa? — thiếu thì sửa trước khi ghi file.
