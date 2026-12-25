# Animal Cam

A Home Assistant add-on that watches Blink cameras for new clips, makes vertical videos
for Instagram Reels, and asks on your phone whether to post each one. Clips are checked
for animals and people locally. **Instagram posting isn't built yet**: approved clips are
only marked as approved.

## Install

1. In Home Assistant, go to Settings > Apps > Install app > menu > Repositories and add
   `https://github.com/tfranovic/animal-cam`.
2. Install Animal Cam. It builds on your machine and needs about 3 GB of disk.
3. On the Configuration tab, enter your Blink login and your phone's notify action
   (`mobile_app_...`), save, then start it.
4. If Blink sends a verification code, reply to the notification with it.

The first start asks about the newest clip from the last 24 hours, if there is one.

## Good to know

- `ask_always` asks about every clip. `auto_when_sure` approves clear animal clips and
  asks about the rest, including any that may show a person.
- Clips are in Media under `animal_cam`. Originals are kept; converted copies are removed
  after 14 days, and clips you never answered expire with them.
- The Blink connection is unofficial (blinkpy) and may break when Blink changes things.

## Development

Needs Python 3.13 and ffmpeg.

    python3.13 -m venv .venv
    .venv/bin/pip install -r animal_cam/requirements.txt pytest pyyaml
    .venv/bin/python -m pytest tests
