# Grizzly SMS Bot

Small Docker bot that repeatedly calls the Grizzly SMS `getNumber` endpoint until
it gets a phone number. When a number is acquired, the bot sends one notification
to an ntfy topic.

## How It Works

The bot starts several worker threads. Each worker calls the Grizzly SMS API with
the configured service, country, max price, and optional provider IDs.

When Grizzly returns:

```text
ACCESS_NUMBER:<activation_id>:<phone_number>
```

the bot logs the number and sends a notification to ntfy.

If Grizzly returns `NO_NUMBERS`, the bot keeps polling. If Grizzly returns an HTTP
error, the bot pauses briefly before sending more requests.

## Local Modifications

Upstream acquires a number, notifies, and then keeps polling and buying forever.
This clone instead holds **one** number at a time and runs a full attempt loop:

1. Acquire a number, push it to ntfy, and pause all workers.
2. Poll `getStatus` every `CODE_POLL_SECONDS` for up to `HOLD_SECONDS`.
   - `STATUS_OK:<code>` — push the code as an urgent notification and exit 0.
   - Nothing in time — `setStatus=8` to cancel (refunds it) and resume hunting.
3. Any number won by a racing worker while one is already held is cancelled
   immediately, which is what bounds spending.

`compose.yaml` uses `restart: "no"` so the clean exit on success is not undone
by Docker relaunching the container.

### Things learned the hard way

- **Abandoned rentals are refunded automatically.** A number left untouched for
  70 minutes came back as `STATUS_CANCEL` with the balance fully restored, so a
  dud costs nothing. Cancelling early only frees the slot sooner.
- **A code only arrives after the number is typed into Apple by hand.** Waiting
  for one unattended is pointless; `HOLD_SECONDS` is really "how long you get to
  react to the notification".
- **A number can be re-armed for another SMS** with `setStatus=3`, which answers
  `ACCESS_RETRY_GET` and moves it to `STATUS_WAIT_RESEND`. Reports that these
  numbers only ever receive one code are wrong; the retry action just isn't
  widely known. The bot re-arms after every code it sees.
- **Codes can arrive unprompted.** A rental delivered an Apple code 110 seconds
  after purchase, before the number had been entered anywhere — recycled numbers
  carry queued messages, or are contended by other renters. So a code is not
  proof of a successful attempt and must not end the run.
- **A delivered SMS makes the rental non-refundable.** `setStatus=8` then returns
  `BAD_ACTION`, and the charge sticks. This is the only way to actually lose
  money here, which is why the bot keeps holding and re-arming instead of
  discarding a paid-for number.
- Because duds are free, `PROVIDER_IDS` is left empty: volume beats selectivity.

## Requirements

- [Docker](https://www.docker.com/) with Docker Compose
- A [Grizzly SMS](https://grizzlysms.com/) API key
- An [ntfy](https://ntfy.sh/) topic URL

ntfy is a simple notification app. This bot uses it to send a push notification
when Grizzly SMS returns a phone number.

## Quick Start

```bash
cp .env.example .env
```

Edit `.env` with your own values:

```env
GRIZZLY_API_KEY=your_grizzly_api_key
SERVICE=wx
COUNTRY=62
MAX_PRICE=2
PROVIDER_IDS=311

NTFY_URL=https://ntfy.sh/your-topic

THREADS=10
MAX_REQUESTS_PER_SECOND=5
REQUEST_TIMEOUT_SECONDS=10
STATUS_EVERY_REQUESTS=100
LOG_LEVEL=INFO
```

By default, this example targets **Apple** with `SERVICE=wx` and **Turkey** with
`COUNTRY=62`. You can verify service and country codes in the Grizzly SMS
[API documentation](https://grizzlysms.com/docs-old), the
[Apple service page](https://grizzlysms.com/apple), and the
[price/country table](https://grizzlysms.com/price).

Start the bot:

```bash
docker-compose up -d --build
```

Watch logs:

```bash
docker-compose logs -f --tail=100
```

Stop the bot:

```bash
docker-compose down
```

Note: this machine has the standalone `docker-compose` binary (Homebrew) but not
the `docker compose` CLI plugin, so the hyphenated form is required. Docker runs
under Colima — start it with `colima start` if the daemon is not reachable.

## Configuration

| Variable | Required | Description |
| --- | --- | --- |
| `GRIZZLY_API_KEY` | yes | Your Grizzly SMS API key. |
| `SERVICE` | yes | Grizzly service code. The example `wx` is Apple. See the [API docs](https://grizzlysms.com/docs-old) and [Apple page](https://grizzlysms.com/apple). |
| `COUNTRY` | yes | Grizzly country code. The example `62` is Turkey. See the [API docs](https://grizzlysms.com/docs-old) and [price/country table](https://grizzlysms.com/price). |
| `MAX_PRICE` | yes | Maximum price accepted by Grizzly SMS. |
| `PROVIDER_IDS` | no | Comma-separated provider IDs. Leave empty to omit `providerIds`. |
| `NTFY_URL` | yes | ntfy topic URL used for notifications. |
| `THREADS` | yes | Number of worker threads. |
| `MAX_REQUESTS_PER_SECOND` | yes | Global request start limit shared by all workers. |
| `REQUEST_TIMEOUT_SECONDS` | yes | HTTP timeout for Grizzly and ntfy requests. |
| `STATUS_EVERY_REQUESTS` | no | Log a progress message every N requests. Defaults to `100`. |
| `HOLD_SECONDS` | no | How long to hold a number waiting for the SMS before cancelling and resuming. Defaults to `600`. |
| `CODE_POLL_SECONDS` | no | Interval between `getStatus` polls while holding. Defaults to `5`. |
| `LOG_LEVEL` | no | Python logging level, for example `INFO` or `DEBUG`. |
| `GRIZZLY_API_URL` | no | Override the Grizzly API endpoint. Mostly useful for debugging. |

## Logs

At `LOG_LEVEL=INFO`, the bot logs startup, ntfy connectivity, progress, errors,
and acquired numbers.

Example:

```text
startup service=wx country=62 maxPrice=2 providerIds=311 workers=10 limit=5.0/s
ntfy test: OK
still polling requests=100 no_numbers=100 acquired=0
still polling requests=200 no_numbers=200 acquired=0
number acquired worker=4 activation=123456 number=33612345678
notification sent activation=123456
```

## Provider IDs

`PROVIDER_IDS` is optional.

Use a provider:

```env
PROVIDER_IDS=311
```

Use multiple providers:

```env
PROVIDER_IDS=311,312
```

Do not send `providerIds` at all:

```env
PROVIDER_IDS=
```

## Tuning

Start with conservative values:

```env
THREADS=5
MAX_REQUESTS_PER_SECOND=2
```

Increase them slowly if your machine, network, and Grizzly SMS account can handle
it. If you receive HTTP errors, lower `THREADS` or `MAX_REQUESTS_PER_SECOND`.




## Running Without Docker

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
set -a
source .env
set +a
python bot.py
```
