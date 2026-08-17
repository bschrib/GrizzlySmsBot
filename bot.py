from __future__ import annotations

import json
import logging
import os
import signal
import threading
import time
from dataclasses import dataclass

import requests
from requests.adapters import HTTPAdapter


LOG = logging.getLogger("grizzlysms")
API_URL = "https://api.grizzlysms.com/stubs/handler_api.php"


def env_required(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise ValueError(f"{name} is required")
    return value


def env_int(name: str, minimum: int = 1) -> int:
    value = int(env_required(name))
    if value < minimum:
        raise ValueError(f"{name} must be >= {minimum}")
    return value


def env_int_optional(name: str, default: int, minimum: int = 1) -> int:
    value = int(os.getenv(name, default))
    if value < minimum:
        raise ValueError(f"{name} must be >= {minimum}")
    return value


def env_float(name: str, minimum: float = 0.1) -> float:
    value = float(env_required(name))
    if value < minimum:
        raise ValueError(f"{name} must be >= {minimum}")
    return value


def env_float_optional(name: str, default: float, minimum: float = 0.1) -> float:
    value = float(os.getenv(name, default))
    if value < minimum:
        raise ValueError(f"{name} must be >= {minimum}")
    return value


@dataclass(frozen=True)
class Config:
    api_key: str
    service: str
    country: str
    max_price: str
    provider_ids: str | None
    workers: int
    rate: float
    timeout: float
    status_every: int
    hold_seconds: float
    code_poll_interval: float
    ntfy_url: str
    get_number_action: str = "getNumber"
    api_url: str = API_URL

    @classmethod
    def from_env(cls) -> Config:
        return cls(
            api_key=env_required("GRIZZLY_API_KEY"),
            service=env_required("SERVICE"),
            country=env_required("COUNTRY"),
            max_price=env_required("MAX_PRICE"),
            provider_ids=os.getenv("PROVIDER_IDS", "").strip() or None,
            workers=env_int("THREADS"),
            rate=env_float("MAX_REQUESTS_PER_SECOND"),
            timeout=env_float("REQUEST_TIMEOUT_SECONDS", 1),
            status_every=env_int_optional("STATUS_EVERY_REQUESTS", 100),
            hold_seconds=env_float_optional("HOLD_SECONDS", 600, 30),
            code_poll_interval=env_float_optional("CODE_POLL_SECONDS", 5, 1),
            ntfy_url=env_required("NTFY_URL"),
            get_number_action=os.getenv("GETNUMBER_ACTION", "getNumber").strip() or "getNumber",
            api_url=os.getenv("GRIZZLY_API_URL", API_URL),
        )

    @property
    def params(self) -> dict[str, str]:
        params = {
            "api_key": self.api_key,
            "action": self.get_number_action,
            "service": self.service,
            "country": self.country,
            "maxPrice": self.max_price,
        }
        if self.provider_ids:
            params["providerIds"] = self.provider_ids
        return params


class RateLimiter:
    def __init__(self, rate: float) -> None:
        self.interval = 1 / rate
        self.next_request = time.monotonic()
        self.lock = threading.Lock()

    def wait(self, stop: threading.Event) -> bool:
        while not stop.is_set():
            with self.lock:
                delay = self.next_request - time.monotonic()
                if delay <= 0:
                    self.next_request = time.monotonic() + self.interval
                    return True
            stop.wait(min(delay, 0.25))
        return False

    def pause(self, seconds: float) -> None:
        with self.lock:
            self.next_request = max(self.next_request, time.monotonic() + seconds)


def parse_number(body: str) -> tuple[str, str] | None:
    """Accept both response shapes.

    getNumber replies with ACCESS_NUMBER:<activation>:<phone>, while getNumberV2
    replies with JSON carrying activationId/phoneNumber.
    """
    if body.startswith("{"):
        try:
            data = json.loads(body)
        except ValueError:
            return None
        activation = data.get("activationId")
        phone = data.get("phoneNumber")
        if activation and phone:
            return str(activation), str(phone)
        return None

    parts = body.split(":", 2)
    if len(parts) == 3 and parts[0] == "ACCESS_NUMBER" and all(parts[1:]):
        return parts[1], parts[2]
    return None


def format_number(digits: str) -> tuple[str, str]:
    """Group a Grizzly number for reading at a glance.

    Returns (full, local). 905061177126 -> ("90-506-117-7126", "506-117-7126").
    The local form is what gets typed on the iPad, since Apple prefills +90.
    """
    if len(digits) == 12 and digits.startswith("90"):
        rest = digits[2:]
        local = f"{rest[:3]}-{rest[3:6]}-{rest[6:]}"
        return f"90-{local}", local
    return digits, digits


def new_session() -> requests.Session:
    session = requests.Session()
    session.mount("https://", HTTPAdapter(max_retries=0, pool_maxsize=1))
    session.headers["User-Agent"] = "grizzlysms-stock-watcher/1.0"
    return session


class Bot:
    def __init__(self, config: Config) -> None:
        self.config = config
        self.stop = threading.Event()
        self.limiter = RateLimiter(config.rate)
        self.ntfy = new_session()
        self.ntfy_lock = threading.Lock()
        self.seen_lock = threading.Lock()
        self.seen_activations: set[str] = set()
        self.hold_lock = threading.Lock()
        self.holding = threading.Event()
        self.status_lock = threading.Lock()
        self.total_requests = 0
        self.no_numbers = 0

    def send_notification(self, title: str, message: str, urgent: bool = False) -> bool:
        try:
            with self.ntfy_lock:
                response = self.ntfy.post(
                    self.config.ntfy_url,
                    data=message.encode(),
                    headers={
                        "Title": title,
                        "Priority": "urgent" if urgent else "default",
                        "Tags": "telephone_receiver" if urgent else "white_check_mark",
                    },
                    timeout=self.config.timeout,
                )
            return response.ok
        except requests.RequestException as error:
            LOG.warning("ntfy error: %s", type(error).__name__)
            return False

    def mark_seen(self, activation_id: str) -> bool:
        with self.seen_lock:
            if activation_id in self.seen_activations:
                return False
            self.seen_activations.add(activation_id)
            return True

    def record_request(self, no_number: bool = False) -> None:
        with self.status_lock:
            self.total_requests += 1
            if no_number:
                self.no_numbers += 1
            if self.total_requests % self.config.status_every != 0:
                return
            with self.seen_lock:
                acquired = len(self.seen_activations)
            LOG.info(
                "still polling requests=%s no_numbers=%s acquired=%s",
                self.total_requests,
                self.no_numbers,
                acquired,
            )

    def claim_hold(self) -> bool:
        """Only one rented number is held at a time; extras are cancelled at once."""
        with self.hold_lock:
            if self.holding.is_set():
                return False
            self.holding.set()
            return True

    def release_hold(self) -> None:
        with self.hold_lock:
            self.holding.clear()

    def api_call(self, session: requests.Session, **params: str) -> str | None:
        query = {"api_key": self.config.api_key}
        query.update(params)
        action = params.get("action", "?")
        try:
            response = session.get(
                self.config.api_url, params=query, timeout=self.config.timeout
            )
        except requests.RequestException as error:
            LOG.warning("Grizzly %s network error: %s", action, type(error).__name__)
            return None
        if response.status_code != 200:
            LOG.warning("Grizzly %s HTTP %s", action, response.status_code)
            return None
        return response.text.strip()

    def cancel_activation(self, session: requests.Session, activation_id: str) -> bool:
        body = self.api_call(
            session, action="setStatus", status="8", id=activation_id
        )
        LOG.info("cancel activation=%s result=%s", activation_id, body or "no-response")
        return body == "ACCESS_CANCEL"

    def get_balance(self, session: requests.Session) -> str | None:
        body = self.api_call(session, action="getBalance")
        if body and body.startswith("ACCESS_BALANCE:"):
            return body.split(":", 1)[1]
        return None

    def notify_release(
        self,
        session: requests.Session,
        activation_id: str,
        phone_number: str,
        cancelled: bool,
    ) -> None:
        full, _ = format_number(phone_number)
        balance = self.get_balance(session)
        outcome = "Cancelled and refunded" if cancelled else "Cancel refused, retrying"
        message = f"+{full}\n{outcome}\nActivation: {activation_id}"
        if balance:
            message += f"\nBalance: ${balance}"
        message += "\nBack to hunting."
        self.send_notification("GRIZZLY NUMBER RELEASED", message)

    def schedule_cancel(self, activation_id: str, phone_number: str = "") -> None:
        """Retry a refused cancel in the background.

        Grizzly answers EARLY_CANCEL_DENIED for roughly the first minute after a
        purchase. Without a retry the rental stays charged until it expires,
        which ties up balance that is needed to buy the next number.
        """

        def retry() -> None:
            session = new_session()
            try:
                for _ in range(20):
                    if self.stop.wait(60):
                        return
                    if self.cancel_activation(session, activation_id):
                        LOG.info("late cancel succeeded activation=%s", activation_id)
                        if phone_number:
                            self.notify_release(
                                session, activation_id, phone_number, True
                            )
                        return
            finally:
                session.close()

        threading.Thread(
            target=retry, name=f"cancel-{activation_id}", daemon=True
        ).start()

    def wait_for_code(
        self, session: requests.Session, activation_id: str, deadline: float
    ) -> str | None:
        """Poll getStatus until an SMS lands or `deadline` passes."""
        while not self.stop.is_set() and time.monotonic() < deadline:
            body = self.api_call(session, action="getStatus", id=activation_id)
            if body and body.startswith("STATUS_OK:"):
                return body.split(":", 1)[1]
            if body == "STATUS_CANCEL":
                LOG.info("activation=%s cancelled upstream", activation_id)
                return None
            self.stop.wait(self.config.code_poll_interval)
        return None

    def collect_codes(
        self, session: requests.Session, activation_id: str, phone_number: str
    ) -> list[str]:
        """Push every SMS this rental receives, re-arming after each one.

        A code can arrive unprompted, before the number has been entered into
        Apple at all — recycled numbers carry queued messages from whoever held
        them last. So a code is not treated as the end of the attempt: the
        rental is re-armed with setStatus=3 and kept watching. Once any code has
        been delivered the rental is already paid for and can no longer be
        cancelled, which makes holding on strictly better than letting go.
        """
        codes: list[str] = []
        full, _ = format_number(phone_number)
        deadline = time.monotonic() + self.config.hold_seconds

        while not self.stop.is_set():
            code = self.wait_for_code(session, activation_id, deadline)
            if not code:
                return codes

            codes.append(code)
            LOG.info(
                "CODE RECEIVED activation=%s code=%s (#%d)",
                activation_id,
                code,
                len(codes),
            )
            title = "APPLE CODE" if len(codes) == 1 else f"APPLE CODE #{len(codes)}"
            self.send_notification(
                title,
                f"Code: {code}\nNumber: +{full}\nActivation: {activation_id}",
                urgent=True,
            )

            body = self.api_call(
                session, action="setStatus", status="3", id=activation_id
            )
            LOG.info("re-arm activation=%s result=%s", activation_id, body or "no-response")
            if body != "ACCESS_RETRY_GET":
                return codes
            deadline = time.monotonic() + self.config.hold_seconds

        return codes

    def notify_purchase(self, activation_id: str, phone_number: str) -> None:
        minutes = self.config.hold_seconds / 60
        full, local = format_number(phone_number)
        message = (
            f"Enter: {local}\n"
            f"Full: +{full}\n"
            f"Activation: {activation_id}\n"
            f"Auto-cancels in {minutes:.0f} min if no code arrives."
        )
        if self.send_notification("GRIZZLY NUMBER ACQUIRED", message, urgent=True):
            LOG.info("notification sent activation=%s", activation_id)
        else:
            LOG.warning("notification failed activation=%s", activation_id)

    def poll_worker(self, worker_id: int) -> None:
        session = new_session()
        try:
            while not self.stop.is_set():
                if self.holding.is_set():
                    # A number is being held; stay off the API until it resolves.
                    self.stop.wait(0.5)
                    continue
                if not self.limiter.wait(self.stop):
                    break
                self.poll_once(session, worker_id)
        finally:
            session.close()

    def poll_once(self, session: requests.Session, worker_id: int) -> None:
        try:
            response = session.get(
                self.config.api_url,
                params=self.config.params,
                timeout=self.config.timeout,
            )
        except requests.RequestException as error:
            LOG.warning("Grizzly network error: %s", type(error).__name__)
            self.stop.wait(1)
            return

        if response.status_code != 200:
            self.record_request()
            delay = 2.0
            self.limiter.pause(delay)
            LOG.warning("Grizzly HTTP %s: pause %.1fs", response.status_code, delay)
            return

        body = response.text.strip()
        if body == "NO_NUMBERS":
            self.record_request(no_number=True)
            return

        self.record_request()

        number = parse_number(body)
        if not number:
            self.limiter.pause(2)
            LOG.warning("Grizzly response: %s", body[:100])
            return

        activation_id, phone_number = number
        if not self.mark_seen(activation_id):
            return

        if not self.claim_hold():
            LOG.info("already holding a number; cancelling extra activation=%s", activation_id)
            if not self.cancel_activation(session, activation_id):
                self.schedule_cancel(activation_id)
            return

        try:
            LOG.info(
                "number acquired worker=%s activation=%s number=%s",
                worker_id,
                activation_id,
                phone_number,
            )
            self.notify_purchase(activation_id, phone_number)

            codes = self.collect_codes(session, activation_id, phone_number)

            if codes:
                # A delivered SMS makes the rental non-refundable, so there is
                # nothing to reclaim. Keep hunting rather than ending the run —
                # an unsolicited code is not a successful attempt.
                LOG.info(
                    "activation=%s delivered %d code(s); releasing and resuming hunt",
                    activation_id,
                    len(codes),
                )
                return

            if self.stop.is_set():
                # Shut down mid-hold. Leave the rental alone: the user may be
                # entering it into Apple right now, and an untouched rental is
                # refunded automatically when it expires.
                LOG.info("shutting down while holding activation=%s; leaving it active", activation_id)
                return

            LOG.info(
                "no code in %.0fs; cancelling activation=%s and resuming hunt",
                self.config.hold_seconds,
                activation_id,
            )
            cancelled = self.cancel_activation(session, activation_id)
            self.notify_release(session, activation_id, phone_number, cancelled)
            if not cancelled:
                self.schedule_cancel(activation_id, phone_number)
        finally:
            self.release_hold()

    def run(self) -> None:
        cfg = self.config
        LOG.info(
            "startup action=%s service=%s country=%s maxPrice=%s providerIds=%s "
            "workers=%s limit=%.1f/s",
            cfg.get_number_action,
            cfg.service,
            cfg.country,
            cfg.max_price,
            cfg.provider_ids or "none",
            cfg.workers,
            cfg.rate,
        )
        result = self.send_notification(
            "Grizzly SMS startup test",
            f"Bot active: {cfg.workers} workers, limit {cfg.rate:g} req/s.",
        )
        LOG.info("ntfy test: %s", "OK" if result else "FAILED")

        threads = [
            threading.Thread(target=self.poll_worker, args=(worker,), name=f"poll-{worker}")
            for worker in range(1, cfg.workers + 1)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

    def close(self) -> None:
        self.stop.set()
        self.ntfy.close()


def main() -> int:
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO"),
        format="%(asctime)s | %(levelname)s | %(threadName)s | %(message)s",
    )
    try:
        bot = Bot(Config.from_env())
    except (ValueError, OSError) as error:
        LOG.error("startup failed: %s", error)
        return 2

    def shutdown(_signal: int, _frame: object) -> None:
        LOG.info("shutdown requested")
        bot.stop.set()

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    try:
        bot.run()
    finally:
        bot.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
