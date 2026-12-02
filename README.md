# Gamas Bot

Gamas Bot is a Persian-first Telegram bot and Mini App for transcribing audio/video, extracting text from documents, and generating structured study booklets, interactive HTML quizzes, and Office exports (Word, Excel, PowerPoint, PDF).

## Key Capabilities
- **Media & Document Processing**: Transcribes audio/video (`ffmpeg` + STT providers) and extracts text from PDF, DOCX, PPTX, TXT, MD, CSV, and TSV files.
- **Booklets & Interactive Review**: Generates source-grounded study booklets (Word + PDF + interactive HTML) and spaced-repetition quizzes.
- **Free Office**: Multi-message or text-file workspace that exports directly to Word, Excel, PowerPoint, PDF, or a full booklet.
- **Billing & Admin**: Coin-based wallet, referral rewards, admin panel, and live Mini App integration.

## Quick Start
```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
python -m gamas_bot
```

## Documentation
- [Deployment](docs/DEPLOYMENT.md) — cPanel, Windows, Mini App, health checks, smoke tests
- [Providers and routing](docs/PROVIDERS.md): default models are `deepseek-v4.1-flash`, `gemini-3.5-flash-lite`, and `nvidia/nemotron-3.5-super-vl:free`.
- [Docs Index](docs/README.md)
- [Architecture](ARCHITECTURE.md)
- [API Contract](API_CONTRACT.md)
- [Database Design](DATABASE_DESIGN.md)
- [Agent Guidelines](AGENTS.md)
