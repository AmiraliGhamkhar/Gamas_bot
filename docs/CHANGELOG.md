# Changelog

A short record of documentation and release-level changes. Detailed technical
behavior belongs in its canonical guide; historical implementation notes are
preserved in [the archived changelog](archive/CHANGELOG_HISTORY.md).

## Unreleased

- Mini App support/purchase links now route through the configured bot username;
  referral URLs use the bot's stable referral code so `/start ref_…` attribution
  works. Non-audio booklet builds reserve 600 seconds and refund the hold on
  failed delivery; their edited progress updates use the same milestones as
  audio booklets.
- Consolidated documentation ownership and navigation. Deployment now covers
  installation and first setup; operations owns updates, backups, monitoring,
  retention and host sizing. Provider routing and settings are explained in
  their respective canonical guides, with `.env.example` as the environment
  variable inventory.
