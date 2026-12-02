# Features

This page summarizes the user-facing workflows in the current bot and Mini App.
Exact settings, routes and pipeline behavior are documented in the linked
operator and maintainer guides.

## Media and documents

- Users can submit supported audio/video, voice messages and PowerPoint
  presentations for transcription. Media is decoded by the PyAV-backed worker;
  there is no system `ffmpeg` requirement. Speech recognition uses the configured
  STT route order.
- The bot extracts text from supported PDF, DOCX, PPTX, TXT, Markdown, CSV and
  TSV inputs. Image-only PDFs are not OCRed.
- Transcript-first delivery is preserved when optional note generation or
  rendering fails. A completed job offers the available outputs through
  Telegram download actions.

## Notes, booklets and quizzes

- The document workflow offers full source-grounded notes and a quick-review
  form. Structured notes can be rendered to Word and PDF; the full booklet may
  also include a standalone interactive HTML review sheet.
- Long source material is planned and split according to provider-aware budgets;
  the pipeline checks source coverage and reports incomplete outcomes rather
  than silently truncating the input. See the
  [booklet pipeline](BOOKLET_PIPELINE.md).
- Users can request multiple-choice quizzes from their material and review them
  in the Mini App's **مرور** tab.

## Free Office

The **آفیس رایگان** workflow accepts pasted text and supported text files. It
can build a full booklet or selected Word, Excel, PowerPoint and PDF outputs.
Its jobs are subject to file, content, concurrency and output limits; they do
not spend the user's transcription credit. See [Configuration](CONFIGURATION.md)
and [Operations](OPERATIONS.md).

## Telegram Mini App

The same-origin React app is served under `/app/` and uses `/api/v1/*` for
account, library, private Review, public Explore, and reward endpoints. The four
tabs currently shown are:

1. **مرور** — questions from the user's own Study Packs and older resolvable
   library groups; records answers and can submit a question for Explore review.
2. **کتابخانه** — Study Packs, processing state, assets and private downloads.
3. **اکسپلور** — a cursor-paginated public question feed; a correct answer to
   an approved question may earn reward points.
4. **حساب من** — identity, credit, plan, payments, referrals and rewards. A
   **کیف پول** sheet links purchase actions back to the Telegram bot.

The server is authoritative for identity, ownership, ranking, prices, balances,
answers and rewards. See [API Contract](../API_CONTRACT.md) and
[Mini App design](../miniapp/DESIGN.md).
