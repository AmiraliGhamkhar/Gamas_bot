# Features

## 1. Media & Document Intake
- **Audio & Video**: Voice notes, MP3, M4A, OGG, WAV, MP4, MKV, and WebM are normalized via `ffmpeg` and transcribed using configured STT providers.
- **Documents**: Extracts text from `.pdf`, `.docx`, `.pptx`, `.txt`, `.md`, `.csv`, and `.tsv` files.
- **Library**: Every processed file and generated output is saved to the user's personal library.

## 2. Booklets & Interactive Quizzes
- **Full Booklet (`📘 جزوهٔ کامل — Word + PDF`)**: Source-grounded structured notes exported as Word, PDF, and an interactive HTML review sheet.
- **Quick Review (`⚡ مرور سریع — Word + PDF`)**: Condensed study summary in Word and PDF.
- **Interactive Quizzes**: Multiple-choice and review questions generated from document content, playable in the Telegram Mini App.
- **Complete processing**: a long source is never truncated to fit a model request — it is chunked, every chunk is processed, and the result is verified against the full source before delivery. See [the booklet pipeline](BOOKLET_PIPELINE.md).

## 3. Free Office (`آفیس رایگان`)
- Accepts multi-message pasted text or text files (`.txt`, `.md`, `.markdown`, `.csv`, `.tsv`).
- Uses the same unified output UI as booklet creation:
  - `📘 جزوهٔ کامل — Word + PDF` (builds Word + PDF + HTML booklet)
  - `📝 Word`
  - `📊 Excel`
  - `📖 PowerPoint`
  - `📕 PDF`
- Enforces configurable character, file-size, and concurrency limits.

## 4. Mini App
- **Library Tab**: Browse saved documents, booklets, and Office exports.
- **Review Tab**: Interactive spaced-repetition flashcards and quizzes.
- **Wallet & Referrals**: View coin balance, transaction history, and referral links.
