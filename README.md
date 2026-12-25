# Animal Cam

A Home Assistant add-on that watches Blink cameras for new clips, makes vertical videos
for Instagram Reels, and asks on your phone whether to post each one. Clips are checked
for animals and people locally.

## Install

1. In Home Assistant, go to Settings > Apps > Install app > menu > Repositories and add
   `https://github.com/tfranovic/animal-cam`.
2. Install Animal Cam. It builds on your machine and needs about 3 GB of disk.
3. On the Configuration tab, enter your Blink login and your phone's notify action
   (`mobile_app_...`), save, then start it.
4. If Blink sends a verification code, reply to the notification with it.

On every start it catches up on clips from the last 7 days (adjustable) that weren't handled
yet, oldest first. The approval mode applies to these too.

## Connect Instagram

Needs an Instagram Business or Creator account and a Cloudflare account.

1. **Cloudflare:** create a private R2 bucket. Under R2 > API Tokens > Manage, create a token
   with Object Read & Write for that bucket only. Note the access key ID, secret access key
   and S3 API address.
2. **Meta:** at developers.facebook.com, create an app owned by a business portfolio, with the
   use case for managing messaging and content on Instagram. Choose Customize > API setup
   with Unified login. In the configuration, keep the `instagram_basic` and
   `instagram_content_publish` permissions and, if offered, a token that never expires.
   Under Generate access tokens, add your account as an Instagram Tester, accept the invite on
   Instagram's website (Settings > Website permissions > Apps and websites > Tester invites),
   then choose Generate token. Tokens from older Instagram login apps work too.
3. Enter these on the Configuration tab, turn on Post to Instagram, and restart the add-on.

Each video is on R2 only while Instagram fetches it, behind a link that expires in an hour.

## The Animal Cam page

Turn on Show in sidebar, or choose Open web UI. It lists every clip and what happened to it, and
lets you watch, post or skip clips. "Check and upload missing clips" compares the clips still on
Blink (up to 60 days) with this list and with your Instagram posts, and handles the ones that
were not uploaded, oldest first, using your approval mode and daily limit. Skipped clips stay
skipped. Posts that are no longer on Instagram are marked, not posted again.

## Good to know

- `ask_always` asks about every clip. `auto_when_sure` approves clear animal clips and
  asks about the rest, including any that may show a person.
- Clips are in Media under `animal_cam`. Originals are kept; converted copies are removed
  after 14 days, and clips you never answered expire with them.
- The Blink connection is unofficial (blinkpy) and may break when Blink changes things.

## Development

Needs Python 3.13 and ffmpeg.

    python3.13 -m venv .venv
    .venv/bin/pip install -r animal_cam/requirements.txt pytest pyyaml botocore
    .venv/bin/python -m pytest tests
