import csv
import json
import re
import sys
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional


BASE_DIR = Path(__file__).resolve().parent
SCHEDULE_PATH = BASE_DIR / "schedules.json"
LOG_PATH = BASE_DIR / "delivery_log.jsonl"


def normalize_phone(raw: str, default_country_code: str = "+91") -> str:
    cleaned = re.sub(r"[^\d+]", "", raw.strip())
    if not cleaned:
        raise ValueError("Phone number cannot be empty.")
    if cleaned.startswith("+"):
        return cleaned
    cc = default_country_code if default_country_code.startswith("+") else f"+{default_country_code}"
    return f"{cc}{cleaned}"


@dataclass
class ScheduledMessage:
    job_id: str
    recipient: str
    message: str
    send_at: str  # ISO format: YYYY-MM-DD HH:MM
    media_path: str = ""
    kind: str = "text"  # "text" | "reminder" | "media"
    status: str = "pending"  # "pending" | "sent" | "failed" | "dry-run"
    last_error: str = ""


@dataclass
class WhatsAppMessenger:
    schedule_path: Path = field(default_factory=lambda: SCHEDULE_PATH)
    log_path: Path = field(default_factory=lambda: LOG_PATH)
    default_country_code: str = "+91"
    backend: str = "pywhatkit"  # "pywhatkit" | "selenium"
    jobs: Dict[str, ScheduledMessage] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.schedule_path = Path(self.schedule_path)
        self.log_path = Path(self.log_path)
        self.load_jobs()

    def load_jobs(self) -> None:
        self.jobs.clear()
        if not self.schedule_path.exists():
            return
        data = json.loads(self.schedule_path.read_text(encoding="utf-8"))
        items = data.get("jobs", []) if isinstance(data, dict) else data
        for row in items:
            job = ScheduledMessage(**row)
            self.jobs[job.job_id] = job

    def save_jobs(self) -> None:
        self.schedule_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"jobs": [asdict(j) for j in self.jobs.values()]}
        tmp = self.schedule_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        tmp.replace(self.schedule_path)

    def schedule_message(
        self,
        recipient: str,
        message: str,
        send_at: str,
        media_path: str = "",
        kind: str = "text",
    ) -> ScheduledMessage:
        phone = normalize_phone(recipient, self.default_country_code)
        dt = datetime.strptime(send_at.strip(), "%Y-%m-%d %H:%M")
        clean_msg = message.strip()
        if not clean_msg and not media_path.strip():
            raise ValueError("Provide a message or a media path.")
        if media_path.strip() and not Path(media_path.strip()).exists():
            raise FileNotFoundError(f"Media file not found: {media_path}")

        job = ScheduledMessage(
            job_id=uuid.uuid4().hex[:8],
            recipient=phone,
            message=clean_msg,
            send_at=dt.strftime("%Y-%m-%d %H:%M"),
            media_path=media_path.strip(),
            kind="media" if media_path.strip() else kind,
            status="pending",
        )
        self.jobs[job.job_id] = job
        self.save_jobs()
        return job

    def schedule_bulk_from_csv(self, csv_path: Path, send_at: str) -> List[ScheduledMessage]:
        """CSV columns supported: phone (required), name (optional), message (optional), media (optional)."""
        path = Path(csv_path)
        if not path.exists():
            raise FileNotFoundError(f"CSV not found: {path}")
        created: List[ScheduledMessage] = []
        with path.open("r", encoding="utf-8", newline="") as f:
            reader = csv.DictReader(f)
            for row in reader:
                raw_phone = (row.get("phone") or "").strip()
                if not raw_phone:
                    continue
                name = (row.get("name") or "").strip()
                msg = (row.get("message") or "").strip()
                if name and "{name}" in msg:
                    msg = msg.replace("{name}", name)
                media = (row.get("media") or "").strip()
                created.append(self.schedule_message(raw_phone, msg, send_at, media_path=media))
        return created

    def _log_delivery(self, job: ScheduledMessage, dry_run: bool) -> None:
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        entry = {
            "logged_at": datetime.now().isoformat(timespec="seconds"),
            "job_id": job.job_id,
            "recipient": job.recipient,
            "kind": job.kind,
            "backend": "dry-run" if dry_run else self.backend,
            "status": job.status,
            "error": job.last_error,
        }
        with self.log_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")

    def dispatch_job(self, job_id: str, dry_run: bool = True) -> ScheduledMessage:
        if job_id not in self.jobs:
            raise KeyError(f"Job '{job_id}' not found.")
        job = self.jobs[job_id]

        if dry_run:
            job.status = "dry-run"
            job.last_error = ""
            self.save_jobs()
            self._log_delivery(job, dry_run=True)
            return job

        try:
            if self.backend == "pywhatkit":
                self._send_via_pywhatkit(job)
            elif self.backend == "selenium":
                self._send_via_selenium(job)
            else:
                raise ValueError(f"Unsupported backend: {self.backend}")
            job.status = "sent"
            job.last_error = ""
        except Exception as exc:
            job.status = "failed"
            job.last_error = str(exc)

        self.save_jobs()
        self._log_delivery(job, dry_run=False)
        return job

    def _send_via_pywhatkit(self, job: ScheduledMessage) -> None:
        import pywhatkit as pwk

        now = datetime.now()
        hour = now.hour
        minute = (now.minute + 2) % 60
        if now.minute + 2 >= 60:
            hour = (hour + 1) % 24

        if job.media_path:
            pwk.sendwhats_image(
                receiver=job.recipient,
                img_path=job.media_path,
                caption=job.message,
                wait_time=15,
                tab_close=True,
            )
        else:
            pwk.sendwhatmsg(
                phone_no=job.recipient,
                message=job.message,
                time_hour=hour,
                time_min=minute,
                wait_time=15,
                tab_close=True,
            )

    def _send_via_selenium(self, job: ScheduledMessage) -> None:
        from selenium import webdriver
        from selenium.webdriver.common.by import By
        from selenium.webdriver.common.keys import Keys
        from selenium.webdriver.support import expected_conditions as EC
        from selenium.webdriver.support.ui import WebDriverWait

        options = webdriver.ChromeOptions()
        profile_dir = BASE_DIR / "chrome_wa_profile"
        options.add_argument(f"--user-data-dir={profile_dir}")

        driver = webdriver.Chrome(options=options)
        try:
            encoded = job.message.replace(" ", "%20")
            driver.get(f"https://web.whatsapp.com/send?phone={job.recipient.lstrip('+')}&text={encoded}")
            wait = WebDriverWait(driver, 45)
            send_btn = wait.until(
                EC.element_to_be_clickable((By.XPATH, "//button[@aria-label='Send']"))
            )
            send_btn.click()
            time.sleep(3)
        finally:
            driver.quit()

    def run_due_jobs(self, dry_run: bool = True) -> List[ScheduledMessage]:
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
        due = [j for j in self.jobs.values() if j.status == "pending" and j.send_at <= now_str]
        results = []
        for job in due:
            results.append(self.dispatch_job(job.job_id, dry_run=dry_run))
        return results


def run_cli() -> None:
    live = "--live" in sys.argv
    backend = "selenium" if "--selenium" in sys.argv else "pywhatkit"
    messenger = WhatsAppMessenger(backend=backend)

    while True:
        print(f"\n=== Automated WhatsApp Messenger (backend={backend}, live={live}) ===")
        print("1. Schedule Single Message / Reminder / Media")
        print("2. Bulk Schedule from CSV")
        print("3. List Scheduled Jobs")
        print("4. Dispatch Job by ID")
        print("5. Dispatch All Due Jobs")
        print("6. Exit")
        choice = input("Choose (1-6): ").strip()

        try:
            if choice == "1":
                recipient = input("Phone (e.g. 9822011223 or +919822011223): ")
                kind = input("Kind (text/reminder/media) [text]: ").strip() or "text"
                msg = input("Message: ")
                media = input("Media path (optional): ").strip()
                default_time = datetime.now().strftime("%Y-%m-%d %H:%M")
                send_at = input(f"Send at (YYYY-MM-DD HH:MM) [{default_time}]: ").strip() or default_time
                job = messenger.schedule_message(recipient, msg, send_at, media_path=media, kind=kind)
                print(f"Scheduled job {job.job_id} -> {job.recipient} at {job.send_at}")
            elif choice == "2":
                csv_file = Path(input("CSV path: ").strip())
                default_time = datetime.now().strftime("%Y-%m-%d %H:%M")
                send_at = input(f"Send at (YYYY-MM-DD HH:MM) [{default_time}]: ").strip() or default_time
                created = messenger.schedule_bulk_from_csv(csv_file, send_at)
                print(f"Scheduled {len(created)} bulk recipient(s).")
            elif choice == "3":
                if not messenger.jobs:
                    print("No scheduled jobs.")
                else:
                    for j in messenger.jobs.values():
                        print(f"{j.job_id} | {j.send_at} | {j.status:<7} | {j.recipient} | {j.kind} | {j.message[:40]}")
            elif choice == "4":
                jid = input("Job ID: ").strip()
                job = messenger.dispatch_job(jid, dry_run=not live)
                print(f"Job {job.job_id} -> status={job.status} {job.last_error}")
            elif choice == "5":
                done = messenger.run_due_jobs(dry_run=not live)
                print(f"Processed {len(done)} due job(s).")
            elif choice == "6":
                break
            else:
                print("Invalid choice.")
        except Exception as exc:
            print(f"Error: {exc}")


def run_gui() -> None:
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    messenger = WhatsAppMessenger()
    root = tk.Tk()
    root.title("Automated WhatsApp Messenger")
    root.geometry("880x520")

    form = ttk.LabelFrame(root, text="Schedule Message / Reminder", padding=10)
    form.pack(fill="x", padx=10, pady=10)

    phone_v = tk.StringVar()
    time_v = tk.StringVar(value=datetime.now().strftime("%Y-%m-%d %H:%M"))
    media_v = tk.StringVar()
    backend_v = tk.StringVar(value="pywhatkit")
    live_v = tk.BooleanVar(value=False)

    ttk.Label(form, text="Phone:").grid(row=0, column=0, sticky="w")
    ttk.Entry(form, textvariable=phone_v, width=24).grid(row=0, column=1, padx=6)

    ttk.Label(form, text="Send At:").grid(row=0, column=2, sticky="w")
    ttk.Entry(form, textvariable=time_v, width=20).grid(row=0, column=3, padx=6)

    ttk.Label(form, text="Backend:").grid(row=0, column=4, sticky="w")
    ttk.Combobox(form, textvariable=backend_v, values=("pywhatkit", "selenium"), state="readonly", width=12).grid(row=0, column=5, padx=6)

    ttk.Label(form, text="Message:").grid(row=1, column=0, sticky="nw", pady=(8, 0))
    msg_box = tk.Text(form, height=3, width=68)
    msg_box.grid(row=1, column=1, columnspan=5, sticky="ew", padx=6, pady=(8, 0))

    ttk.Label(form, text="Media:").grid(row=2, column=0, sticky="w", pady=(8, 0))
    ttk.Entry(form, textvariable=media_v, width=52).grid(row=2, column=1, columnspan=4, sticky="ew", padx=6, pady=(8, 0))

    def pick_media() -> None:
        chosen = filedialog.askopenfilename(title="Select Media Attachment")
        if chosen:
            media_v.set(chosen)

    ttk.Button(form, text="Browse", command=pick_media).grid(row=2, column=5, padx=6, pady=(8, 0))

    cols = ("id", "time", "recipient", "kind", "status", "message")
    tree = ttk.Treeview(root, columns=cols, show="headings", height=12)
    for c, w in (("id", 80), ("time", 130), ("recipient", 150), ("kind", 85), ("status", 85), ("message", 310)):
        tree.heading(c, text=c.capitalize())
        tree.column(c, width=w, anchor="w")
    tree.pack(fill="both", expand=True, padx=10)

    def refresh_tree() -> None:
        tree.delete(*tree.get_children())
        for j in messenger.jobs.values():
            tree.insert("", "end", iid=j.job_id, values=(j.job_id, j.send_at, j.recipient, j.kind, j.status, j.message))

    def add_schedule() -> None:
        try:
            messenger.schedule_message(phone_v.get(), msg_box.get("1.0", "end-1c"), time_v.get(), media_v.get())
            refresh_tree()
        except Exception as exc:
            messagebox.showerror("Error", str(exc))

    def import_csv() -> None:
        chosen = filedialog.askopenfilename(filetypes=[("CSV files", "*.csv")])
        if not chosen:
            return
        try:
            created = messenger.schedule_bulk_from_csv(Path(chosen), time_v.get())
            refresh_tree()
            messagebox.showinfo("Bulk Imported", f"Scheduled {len(created)} recipient(s).")
        except Exception as exc:
            messagebox.showerror("Error", str(exc))

    def dispatch_selected() -> None:
        sel = tree.selection()
        if not sel:
            messagebox.showinfo("Select Job", "Select a scheduled job first.")
            return
        messenger.backend = backend_v.get()
        job = messenger.dispatch_job(sel[0], dry_run=not live_v.get())
        refresh_tree()
        messagebox.showinfo("Dispatch Result", f"Status: {job.status}\n{job.last_error}")

    bar = ttk.Frame(root, padding=10)
    bar.pack(fill="x")
    ttk.Button(bar, text="Add Schedule", command=add_schedule).pack(side="left", padx=(0, 6))
    ttk.Button(bar, text="Import Bulk CSV", command=import_csv).pack(side="left", padx=(0, 6))
    ttk.Button(bar, text="Dispatch Selected", command=dispatch_selected).pack(side="left", padx=(0, 6))
    ttk.Checkbutton(bar, text="Live Send (otherwise Dry-Run)", variable=live_v).pack(side="right")

    refresh_tree()
    root.mainloop()


if __name__ == "__main__":
    if "--gui" in sys.argv:
        run_gui()
    else:
        run_cli()