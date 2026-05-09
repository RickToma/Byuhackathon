import React, { useMemo, useState } from "react";
import {
  AlertTriangle,
  CalendarDays,
  Check,
  CheckCircle2,
  Clock3,
  Edit3,
  Mail,
  Phone,
  Receipt,
  Trash2,
  User,
  Users,
} from "lucide-react";

const BYU_EMAIL = "byubowling@byu.edu";
const FULL_ALLEY = 15;
/** Posted desk close (8 PM); last start depends on duration. */
const FACILITY_CLOSE_HOUR = 20;
const WEEKDAY_NAMES = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"];

function getFacilityOpenHour(weekday: number): number | null {
  if (weekday === 0) return null;
  if (weekday === 6) return 11;
  return 12;
}

function reservationOutsidePublishedFacilityHoursTs(start: Date, end: Date): boolean {
  if (end <= start) return true;
  if (start.toDateString() !== end.toDateString()) return true;
  const w = start.getDay();
  if (w === 0) return true;
  const openMin = w === 6 ? 11 * 60 : 12 * 60;
  const closeMin = FACILITY_CLOSE_HOUR * 60;
  const sm = start.getHours() * 60 + start.getMinutes();
  const em = end.getHours() * 60 + end.getMinutes();
  return sm < openMin || em > closeMin;
}

type ReservationStatus = "Pending" | "Confirmed" | "Checked-In" | "Cancelled";
type SortKey = "date" | "name" | "status" | "lanes" | "total";
type SortDir = "asc" | "desc";
type TabKey = "booking" | "admin";

type Reservation = {
  id: number;
  customerName: string;
  phone: string;
  email: string;
  dateStr: string;
  timeStr: string;
  duration: number;
  lanes: number;
  status: ReservationStatus;
  internalNotes: string;
  customerNotes: string;
  totalCost: number;
  ruleLabel: string;
  holdCreatedAt: number;
};

type QuoteResult = {
  isValid: boolean;
  errors: string[];
  hourlyRate: number;
  outsideFee: number;
  total: number;
  ruleLabel: string;
};

const fmtMoney = (n: number) => `$${n.toLocaleString()}`;
const hourToTime = (h: number) => `${String(h).padStart(2, "0")}:00`;

function parseStart(dateStr: string, timeStr: string): Date | null {
  if (!dateStr || !timeStr) return null;
  const d = new Date(`${dateStr}T${timeStr}:00`);
  return Number.isNaN(d.getTime()) ? null : d;
}

function calculatePrice(params: {
  dateStr: string;
  timeStr: string;
  duration: number;
  lanes: number;
  now?: Date;
}): QuoteResult {
  const errors: string[] = [];
  const start = parseStart(params.dateStr, params.timeStr);
  const now = params.now ?? new Date();
  const lanes = params.lanes;
  const duration = params.duration;

  if (!start) {
    return {
      isValid: false,
      errors: ["Please select a valid date and start time."],
      hourlyRate: 0,
      outsideFee: 0,
      total: 0,
      ruleLabel: "Incomplete selection",
    };
  }

  const weekday = start.getDay();
  const hour = start.getHours();
  const isMonday = weekday === 1;
  const isFriSat = weekday === 5 || weekday === 6;
  const endAt = new Date(start.getTime() + duration * 3600000);
  const outsideFee = reservationOutsidePublishedFacilityHoursTs(start, endAt) ? 75 : 0;

  if (weekday === 0) errors.push("BYU Bowling is closed on Sundays.");

  if (isMonday) {
    const sameDay = start.toDateString() === now.toDateString();
    if (sameDay && now.getHours() >= 17) {
      errors.push("Monday same-day booking is only available before 5:00 PM.");
    }
    const isFHEPerLane = hour >= 18 && hour < 21 && lanes <= 2;
    const isMonFullAlley = hour === 21 && lanes === FULL_ALLEY;

    if (isFHEPerLane) {
      if (duration !== 1) errors.push("Monday FHE reservations are 1 hour (6-7, 7-8, or 8-9 PM).");
      if (lanes < 1 || lanes > 2) errors.push("Monday FHE accepts 1 or 2 lanes.");
      const hourlyRate = 25;
      const total = hourlyRate * lanes * duration + outsideFee;
      return {
        isValid: errors.length === 0,
        errors,
        hourlyRate,
        outsideFee,
        total,
        ruleLabel: "Monday FHE ($25/lane/hr, shoes included)",
      };
    }
    if (isMonFullAlley) {
      if (duration !== 1) errors.push("Monday 9-10 PM full-alley block is 1 hour.");
      const hourlyRate = 575;
      const total = hourlyRate * duration + outsideFee;
      return {
        isValid: errors.length === 0,
        errors,
        hourlyRate,
        outsideFee,
        total,
        ruleLabel: "Monday 9-10 PM full alley (M-Th after 5 PM tier)",
      };
    }
    if (hour >= 18 && hour < 21 && lanes > 2) {
      errors.push("Monday 6-9 PM: only 1-2 lane FHE reservations (published hourly blocks).");
    }
    if (hour === 21 && lanes !== FULL_ALLEY) {
      errors.push("Monday 9-10 PM: full alley (15 lanes) only.");
    }
  }

  const msDiff = start.getTime() - now.getTime();
  if (weekday >= 2 && weekday <= 6 && msDiff < 24 * 60 * 60 * 1000) {
    errors.push("Tue-Sat bookings must be at least 24 hours in advance.");
  }
  if (!(isMonday && hour >= 18 && hour < 21 && lanes <= 2) && lanes < 3) {
    errors.push(`Minimum of 3 lanes required for ${WEEKDAY_NAMES[weekday]} reservations.`);
  }

  const monThu = (weekday >= 2 && weekday <= 4) || (weekday === 1 && hour < 18);
  const beforeFive = hour < 17;
  let hourlyRate = 0;
  let ruleLabel = "";

  if (lanes === FULL_ALLEY) {
    if (monThu && beforeFive) hourlyRate = 500;
    if (monThu && !beforeFive) hourlyRate = 575;
    if (isFriSat && beforeFive) hourlyRate = 650;
    if (isFriSat && !beforeFive) hourlyRate = 700;
    ruleLabel = "Full alley (15 lanes, flat /hr)";
  } else if (lanes >= 13 && lanes <= 14) {
    const tier = "13+";
    if (monThu && beforeFive) hourlyRate = 35;
    if (monThu && !beforeFive) hourlyRate = 40;
    if (isFriSat && beforeFive) hourlyRate = 45;
    if (isFriSat && !beforeFive) hourlyRate = 50;
    ruleLabel = `Tier pricing (${tier} lanes)`;
  } else {
    const tier = lanes <= 7 ? "3-7" : "8-12";
    if (monThu && beforeFive) hourlyRate = tier === "3-7" ? 45 : 40;
    if (monThu && !beforeFive) hourlyRate = tier === "3-7" ? 50 : 45;
    if (isFriSat && beforeFive) hourlyRate = tier === "3-7" ? 55 : 50;
    if (isFriSat && !beforeFive) hourlyRate = tier === "3-7" ? 60 : 55;
    ruleLabel = `Tier pricing (${tier} lanes)`;
  }

  if (hourlyRate === 0) errors.push("Selected day/time is outside published policy.");
  if (errors.length > 0) {
    return {
      isValid: false,
      errors,
      hourlyRate: 0,
      outsideFee: 0,
      total: 0,
      ruleLabel: "Adjust date, time, or lane count",
    };
  }
  const base = lanes === FULL_ALLEY ? hourlyRate * duration : hourlyRate * duration * lanes;
  return {
    isValid: true,
    errors,
    hourlyRate,
    outsideFee,
    total: base + outsideFee,
    ruleLabel,
  };
}

function overlapsHour(r: Reservation, hour: number) {
  const startHour = Number(r.timeStr.split(":")[0]);
  const endHour = startHour + r.duration;
  return hour >= startHour && hour < endHour;
}

export default function BYUBowlingReservationAssistant() {
  const [activeTab, setActiveTab] = useState<TabKey>("booking");
  const [employeeAuthed, setEmployeeAuthed] = useState(false);
  const [employeePw, setEmployeePw] = useState("");
  const [sortKey, setSortKey] = useState<SortKey>("date");
  const [sortDir, setSortDir] = useState<SortDir>("asc");
  const [editingId, setEditingId] = useState<number | null>(null);
  const [snapshotDate, setSnapshotDate] = useState("");

  const [name, setName] = useState("");
  const [phone, setPhone] = useState("");
  const [email, setEmail] = useState("");
  const [date, setDate] = useState("");
  const [time, setTime] = useState("18:00");
  const [duration, setDuration] = useState(2);
  const [lanes, setLanes] = useState(3);
  const [notes, setNotes] = useState("");
  const [flash, setFlash] = useState("");

  const [reservations, setReservations] = useState<Reservation[]>([
    {
      id: 1001,
      customerName: "Sample Team",
      phone: "801-555-1010",
      email: "sample@byu.edu",
      dateStr: "2026-05-12",
      timeStr: "19:00",
      duration: 2,
      lanes: 5,
      status: "Confirmed",
      internalNotes: "Birthday group",
      customerNotes: "",
      totalCost: 550,
      ruleLabel: "Tier pricing (3-7 lanes)",
      holdCreatedAt: Date.now(),
    },
  ]);

  const now = useMemo(() => new Date(), []);
  const quote = useMemo(() => calculatePrice({ dateStr: date, timeStr: time, duration, lanes, now }), [date, time, duration, lanes, now]);
  const dayObj = useMemo(() => (date ? new Date(`${date}T12:00:00`) : null), [date]);
  const selectedWeekday = dayObj ? dayObj.getDay() : null;
  const dayLabel = dayObj
    ? dayObj.toLocaleDateString(undefined, { weekday: "long", month: "short", day: "numeric", year: "numeric" })
    : "Not selected";

  const activeReservations = useMemo(
    () => reservations.filter((r) => r.status !== "Cancelled"),
    [reservations],
  );

  function lanesUsedAt(dateStr: string, hour: number, excludeId?: number) {
    return activeReservations
      .filter((r) => r.dateStr === dateStr && r.id !== excludeId && overlapsHour(r, hour))
      .reduce((sum, r) => sum + r.lanes, 0);
  }

  function lanesRemainingForBlock(dateStr: string, startHour: number, blockDuration: number, excludeId?: number) {
    let remaining = FULL_ALLEY;
    for (let h = startHour; h < startHour + blockDuration; h += 1) {
      remaining = Math.min(remaining, FULL_ALLEY - lanesUsedAt(dateStr, h, excludeId));
    }
    return remaining;
  }

  const slotOptions = useMemo(() => {
    if (!date || selectedWeekday === null) return [];
    if (selectedWeekday === 0) return [];
    const openH = getFacilityOpenHour(selectedWeekday);
    if (openH === null) return [];
    const out: Array<{ hour: number; remaining: number; blockedByRule: boolean }> = [];

    if (selectedWeekday === 1) {
      const mondayHours = lanes === FULL_ALLEY ? [21] : [18, 19, 20];
      for (const h of mondayHours) {
        const remaining = lanesRemainingForBlock(date, h, duration);
        const blockedByRule = lanes === FULL_ALLEY ? duration !== 1 : !(lanes >= 1 && lanes <= 2 && duration === 1);
        out.push({ hour: h, remaining, blockedByRule });
      }
      return out;
    }

    for (let h = openH; h <= FACILITY_CLOSE_HOUR - duration; h += 1) {
      const remaining = lanesRemainingForBlock(date, h, duration);
      const isFriSat = selectedWeekday === 5 || selectedWeekday === 6;
      const blockedByRule = isFriSat && h >= 19 && !(lanes === FULL_ALLEY && duration >= 2);
      out.push({ hour: h, remaining, blockedByRule });
    }
    return out;
  }, [date, selectedWeekday, duration, lanes, activeReservations]);

  const selectedSlotRemaining = useMemo(() => {
    if (!date || !time) return FULL_ALLEY;
    const h = Number(time.split(":")[0]);
    return lanesRemainingForBlock(date, h, duration);
  }, [date, time, duration, activeReservations]);

  const canGenerateEmail =
    quote.isValid &&
    selectedSlotRemaining >= lanes &&
    !!name.trim() &&
    !!phone.trim() &&
    !!email.trim() &&
    !!date &&
    !!time;

  const mailSubject = `Reservation Request: ${name || "Guest"} - ${date || "Date TBD"}`;
  const mailBody = [
    "Hello BYU Bowling Team,",
    "",
    "Reservation request details:",
    `- Name: ${name || "(missing)"}`,
    `- Phone: ${phone || "(missing)"}`,
    `- Email: ${email || "(missing)"}`,
    `- Date: ${dayLabel}`,
    `- Start Time: ${time}`,
    `- Duration (Hours): ${duration}`,
    `- Lane Count: ${lanes}`,
    `- Pricing Rule: ${quote.ruleLabel}`,
    `- Total Quote: ${fmtMoney(quote.total)}`,
    `- Notes: ${notes || "None"}`,
    "",
    "I understand this is a request and final confirmation is handled by BYU Bowling.",
  ].join("\n");
  const mailtoHref = `mailto:${BYU_EMAIL}?subject=${encodeURIComponent(mailSubject)}&body=${encodeURIComponent(mailBody)}`;

  const sortedReservations = useMemo(() => {
    const rows = [...reservations].filter((r) => parseStart(r.dateStr, r.timeStr)?.getTime() || 0 >= now.getTime() - 24 * 3600000);
    rows.sort((a, b) => {
      let c = 0;
      if (sortKey === "date") {
        c = (parseStart(a.dateStr, a.timeStr)?.getTime() || 0) - (parseStart(b.dateStr, b.timeStr)?.getTime() || 0);
      } else if (sortKey === "name") c = a.customerName.localeCompare(b.customerName);
      else if (sortKey === "status") c = a.status.localeCompare(b.status);
      else if (sortKey === "lanes") c = a.lanes - b.lanes;
      else c = a.totalCost - b.totalCost;
      return sortDir === "asc" ? c : -c;
    });
    return rows;
  }, [reservations, sortKey, sortDir, now]);

  const editingReservation = useMemo(
    () => reservations.find((r) => r.id === editingId) ?? null,
    [reservations, editingId],
  );

  const timelineHours = useMemo(() => {
    const base = [];
    for (let h = 11; h <= FACILITY_CLOSE_HOUR; h += 1) base.push(h);
    return base;
  }, []);

  function savePendingReservation() {
    if (!canGenerateEmail) return;
    const newReservation: Reservation = {
      id: Date.now(),
      customerName: name.trim(),
      phone: phone.trim(),
      email: email.trim(),
      dateStr: date,
      timeStr: time,
      duration,
      lanes,
      status: "Pending",
      internalNotes: "",
      customerNotes: notes.trim(),
      totalCost: quote.total,
      ruleLabel: quote.ruleLabel,
      holdCreatedAt: Date.now(),
    };
    setReservations((prev) => [...prev, newReservation]);
    setFlash("Pending reservation saved and slot held.");
    window.setTimeout(() => setFlash(""), 2200);
  }

  function setSort(next: SortKey) {
    if (next === sortKey) setSortDir((d) => (d === "asc" ? "desc" : "asc"));
    else {
      setSortKey(next);
      setSortDir("asc");
    }
  }

  function updateReservation(id: number, patch: Partial<Reservation>) {
    setReservations((prev) => prev.map((r) => (r.id === id ? { ...r, ...patch } : r)));
  }

  return (
    <main className="min-h-screen bg-slate-100 px-4 py-8 text-slate-900">
      <section className="mx-auto max-w-7xl overflow-hidden rounded-2xl border border-slate-200 bg-white shadow-sm">
        <header className="bg-[#002E5D] px-6 py-6 text-white">
          <h1 className="text-2xl font-bold">Bowling Reservation &amp; Management System</h1>
          <p className="mt-1 text-sm text-blue-100">BYU-themed booking with lane inventory, employee edits, and timeline visibility.</p>
          <div className="mt-4 inline-flex rounded-lg border border-blue-300/40 bg-white/10 p-1 text-sm">
            <button onClick={() => setActiveTab("booking")} className={`rounded-md px-3 py-1.5 ${activeTab === "booking" ? "bg-white text-[#002E5D]" : "text-blue-100"}`}>Booking</button>
            <button onClick={() => setActiveTab("admin")} className={`rounded-md px-3 py-1.5 ${activeTab === "admin" ? "bg-white text-[#002E5D]" : "text-blue-100"}`}>Admin</button>
          </div>
        </header>

        {activeTab === "booking" && (
          <div className="grid gap-6 p-6 lg:grid-cols-[1.2fr_0.8fr]">
            <div className="space-y-5">
              <div className="rounded-xl border-2 border-[#002E5D] bg-white p-4">
                <p className="flex items-center gap-2 text-xs font-semibold uppercase tracking-wide text-[#002E5D]">
                  <Receipt className="h-4 w-4" />
                  Total Cost
                </p>
                <p className="mt-2 text-sm text-slate-600">{quote.ruleLabel}</p>
                <p className="mt-3 text-4xl font-bold text-[#002E5D]">{fmtMoney(quote.total)}</p>
                <p className="mt-1 text-xs text-slate-500">
                  Hourly: {fmtMoney(quote.hourlyRate)} {lanes === FULL_ALLEY ? "(full alley flat)" : "per lane/hour"}
                  {quote.outsideFee > 0 ? ` + ${fmtMoney(quote.outsideFee)} outside-hours fee` : ""}
                </p>
              </div>

              <div className="grid gap-4 sm:grid-cols-2">
                <label className="text-sm font-medium text-slate-700">
                  <span className="mb-1 flex items-center gap-2"><CalendarDays className="h-4 w-4 text-[#002E5D]" />Date</span>
                  <input type="date" value={date} onChange={(e) => setDate(e.target.value)} className="w-full rounded-lg border border-slate-300 px-3 py-2 focus:border-[#002E5D] focus:outline-none" />
                </label>
                <label className="text-sm font-medium text-slate-700">
                  <span className="mb-1 flex items-center gap-2"><Clock3 className="h-4 w-4 text-[#002E5D]" />Time Slot</span>
                  <select value={time} onChange={(e) => setTime(e.target.value)} className="w-full rounded-lg border border-slate-300 px-3 py-2 focus:border-[#002E5D] focus:outline-none">
                    {slotOptions.length === 0 && <option value="">No available slots</option>}
                    {slotOptions.map((slot) => {
                      const soldOut = slot.remaining <= 0;
                      const unavailable = soldOut || slot.blockedByRule;
                      return (
                        <option key={slot.hour} value={hourToTime(slot.hour)} disabled={unavailable}>
                          {hourToTime(slot.hour)} - {unavailable ? "Sold Out / Unavailable" : `${slot.remaining} lanes remaining`}
                        </option>
                      );
                    })}
                  </select>
                </label>
                <label className="text-sm font-medium text-slate-700">
                  <span className="mb-1">Duration (Hours)</span>
                  <select value={duration} onChange={(e) => setDuration(Number(e.target.value))} className="w-full rounded-lg border border-slate-300 px-3 py-2 focus:border-[#002E5D] focus:outline-none">
                    {[1, 2, 3, 4].map((h) => <option key={h} value={h}>{h}</option>)}
                  </select>
                </label>
                <label className="text-sm font-medium text-slate-700">
                  <span className="mb-1 flex items-center gap-2"><Users className="h-4 w-4 text-[#002E5D]" />Lanes</span>
                  <input type="number" min={1} max={15} value={lanes} onChange={(e) => setLanes(Math.max(1, Math.min(15, Number(e.target.value) || 1)))} className="w-full rounded-lg border border-slate-300 px-3 py-2 focus:border-[#002E5D] focus:outline-none" />
                </label>
              </div>

              <div className="rounded-xl border border-slate-200 bg-slate-50 p-4">
                <h2 className="text-sm font-semibold text-[#002E5D]">Contact Info</h2>
                <div className="mt-3 grid gap-3 sm:grid-cols-2">
                  <label className="text-sm font-medium text-slate-700">
                    <span className="mb-1 flex items-center gap-2"><User className="h-4 w-4 text-[#002E5D]" />Name</span>
                    <input value={name} onChange={(e) => setName(e.target.value)} className="w-full rounded-lg border border-slate-300 px-3 py-2 focus:border-[#002E5D] focus:outline-none" />
                  </label>
                  <label className="text-sm font-medium text-slate-700">
                    <span className="mb-1 flex items-center gap-2"><Phone className="h-4 w-4 text-[#002E5D]" />Phone</span>
                    <input value={phone} onChange={(e) => setPhone(e.target.value)} className="w-full rounded-lg border border-slate-300 px-3 py-2 focus:border-[#002E5D] focus:outline-none" />
                  </label>
                  <label className="text-sm font-medium text-slate-700 sm:col-span-2">
                    <span className="mb-1 flex items-center gap-2"><Mail className="h-4 w-4 text-[#002E5D]" />Email</span>
                    <input type="email" value={email} onChange={(e) => setEmail(e.target.value)} className="w-full rounded-lg border border-slate-300 px-3 py-2 focus:border-[#002E5D] focus:outline-none" />
                  </label>
                  <label className="text-sm font-medium text-slate-700 sm:col-span-2">
                    <span className="mb-1">Customer Notes</span>
                    <textarea rows={3} value={notes} onChange={(e) => setNotes(e.target.value)} className="w-full rounded-lg border border-slate-300 px-3 py-2 focus:border-[#002E5D] focus:outline-none" />
                  </label>
                </div>
              </div>
            </div>

            <div className="space-y-4">
              {(quote.errors.length > 0 || selectedSlotRemaining < lanes) && (
                <div className="rounded-xl border border-red-300 bg-red-50 p-3">
                  <p className="mb-2 flex items-center gap-2 text-sm font-semibold text-red-800"><AlertTriangle className="h-4 w-4" />Validation</p>
                  <ul className="space-y-1 text-sm text-red-700">
                    {quote.errors.map((err) => <li key={err}>- {err}</li>)}
                    {selectedSlotRemaining < lanes && <li>- Not enough lanes remaining for that time block ({selectedSlotRemaining} left).</li>}
                  </ul>
                </div>
              )}

              <div className="rounded-xl border border-slate-200 bg-slate-50 p-4">
                <p className="text-sm font-semibold text-[#002E5D]">Live Availability</p>
                <div className="mt-2 max-h-56 space-y-1 overflow-y-auto text-sm">
                  {slotOptions.map((slot) => {
                    const soldOut = slot.remaining <= 0;
                    const text = soldOut || slot.blockedByRule ? "Unavailable" : `${slot.remaining} lanes remaining`;
                    return (
                      <div key={slot.hour} className="flex items-center justify-between rounded border border-slate-200 bg-white px-2 py-1.5">
                        <span>{hourToTime(slot.hour)}</span>
                        <span className={`font-medium ${soldOut || slot.blockedByRule ? "text-red-700" : "text-emerald-700"}`}>{text}</span>
                      </div>
                    );
                  })}
                </div>
              </div>

              <div className="rounded-xl border border-slate-200 bg-slate-50 p-4">
                <p className="text-sm font-semibold text-[#002E5D]">Important Policies</p>
                <ul className="mt-2 space-y-2 text-sm text-slate-700">
                  <li className="flex gap-2"><CheckCircle2 className="mt-0.5 h-4 w-4 text-[#002E5D]" />Sunday closure is enforced.</li>
                  <li className="flex gap-2"><CheckCircle2 className="mt-0.5 h-4 w-4 text-[#002E5D]" />Monday FHE rules (1-2 lanes, 6-9 PM, 1 hour).</li>
                  <li className="flex gap-2"><CheckCircle2 className="mt-0.5 h-4 w-4 text-[#002E5D]" />Tue-Sat requires 3-lane minimum and 24-hour notice.</li>
                  <li className="flex gap-2"><CheckCircle2 className="mt-0.5 h-4 w-4 text-[#002E5D]" />Fri/Sat: before vs after 5 PM uses different published tier rates.</li>
                </ul>
              </div>

              <div className="grid gap-2">
                <button
                  onClick={savePendingReservation}
                  disabled={!canGenerateEmail}
                  className={`inline-flex w-full items-center justify-center rounded-lg px-4 py-3 text-sm font-semibold text-white ${canGenerateEmail ? "bg-[#002E5D] hover:bg-[#003b77]" : "cursor-not-allowed bg-slate-400"}`}
                >
                  Save Pending Hold
                </button>
                <a
                  href={canGenerateEmail ? mailtoHref : undefined}
                  onClick={(e) => { if (!canGenerateEmail) e.preventDefault(); else savePendingReservation(); }}
                  className={`inline-flex w-full items-center justify-center rounded-lg px-4 py-3 text-sm font-semibold text-white ${canGenerateEmail ? "bg-emerald-700 hover:bg-emerald-800" : "cursor-not-allowed bg-slate-400"}`}
                >
                  Generate Email Request
                </a>
                {flash && <p className="text-xs font-medium text-emerald-700">{flash}</p>}
              </div>
            </div>
          </div>
        )}

        {activeTab === "admin" && (
          <div className="space-y-6 p-6">
            {!employeeAuthed ? (
              <div className="mx-auto max-w-md rounded-xl border border-slate-200 bg-slate-50 p-5">
                <h2 className="text-lg font-semibold text-[#002E5D]">Employee Login</h2>
                <p className="mt-1 text-sm text-slate-600">Demo password: <span className="font-semibold">BYU123</span></p>
                <input type="password" value={employeePw} onChange={(e) => setEmployeePw(e.target.value)} className="mt-3 w-full rounded-lg border border-slate-300 px-3 py-2 focus:border-[#002E5D] focus:outline-none" />
                <button onClick={() => setEmployeeAuthed(employeePw === "BYU123")} className="mt-3 w-full rounded-lg bg-[#002E5D] px-3 py-2 text-sm font-semibold text-white hover:bg-[#003b77]">Login</button>
              </div>
            ) : (
              <>
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <h2 className="text-xl font-semibold text-[#002E5D]">Upcoming Reservations</h2>
                  <button onClick={() => setEmployeeAuthed(false)} className="rounded border border-slate-300 px-3 py-1.5 text-sm">Logout</button>
                </div>

                <div className="overflow-x-auto rounded-xl border border-slate-200">
                  <table className="min-w-full text-sm">
                    <thead className="bg-slate-50 text-left text-slate-700">
                      <tr>
                        <th className="px-3 py-2 cursor-pointer" onClick={() => setSort("date")}>Date/Time</th>
                        <th className="px-3 py-2 cursor-pointer" onClick={() => setSort("name")}>Customer</th>
                        <th className="px-3 py-2 cursor-pointer" onClick={() => setSort("status")}>Status</th>
                        <th className="px-3 py-2 cursor-pointer" onClick={() => setSort("lanes")}>Lanes</th>
                        <th className="px-3 py-2 cursor-pointer" onClick={() => setSort("total")}>Total Cost</th>
                        <th className="px-3 py-2">Actions</th>
                      </tr>
                    </thead>
                    <tbody>
                      {sortedReservations.map((r) => (
                        <tr key={r.id} className="border-t border-slate-100">
                          <td className="px-3 py-2">{r.dateStr} {r.timeStr}</td>
                          <td className="px-3 py-2">{r.customerName}</td>
                          <td className="px-3 py-2">{r.status}</td>
                          <td className="px-3 py-2">{r.lanes}</td>
                          <td className="px-3 py-2 font-semibold text-[#002E5D]">{fmtMoney(r.totalCost)}</td>
                          <td className="px-3 py-2">
                            <div className="flex gap-2">
                              <button onClick={() => setEditingId(r.id)} className="rounded border border-slate-300 p-1.5 hover:bg-slate-50" title="Edit"><Edit3 className="h-4 w-4" /></button>
                              <button onClick={() => updateReservation(r.id, { status: "Checked-In" })} className="rounded border border-emerald-300 p-1.5 text-emerald-700 hover:bg-emerald-50" title="Check in"><Check className="h-4 w-4" /></button>
                              <button onClick={() => setReservations((prev) => prev.filter((x) => x.id !== r.id))} className="rounded border border-red-300 p-1.5 text-red-700 hover:bg-red-50" title="Delete"><Trash2 className="h-4 w-4" /></button>
                            </div>
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>

                <div className="rounded-xl border border-slate-200 bg-slate-50 p-4">
                  <div className="mb-3 flex items-center justify-between">
                    <h3 className="text-lg font-semibold text-[#002E5D]">Daily Snapshot Timeline</h3>
                    <input type="date" value={snapshotDate} onChange={(e) => setSnapshotDate(e.target.value)} className="rounded border border-slate-300 px-2 py-1.5 text-sm" />
                  </div>
                  <div className="space-y-2">
                    {timelineHours.map((h) => {
                      const used = snapshotDate ? lanesUsedAt(snapshotDate, h) : 0;
                      const remaining = FULL_ALLEY - used;
                      return (
                        <div key={h} className="grid grid-cols-[80px_1fr_80px] items-center gap-2 text-sm">
                          <span className="font-medium text-slate-700">{hourToTime(h)}</span>
                          <div className="h-5 rounded bg-slate-200">
                            <div className="h-5 rounded bg-[#002E5D]" style={{ width: `${Math.max(0, Math.min(100, (used / FULL_ALLEY) * 100))}%` }} />
                          </div>
                          <span className={remaining <= 0 ? "font-semibold text-red-700" : "text-slate-600"}>{used}/{FULL_ALLEY}</span>
                        </div>
                      );
                    })}
                  </div>
                </div>
              </>
            )}
          </div>
        )}

        {editingReservation && (
          <EditPanel
            reservation={editingReservation}
            onClose={() => setEditingId(null)}
            onSave={(next) => {
              const priced = calculatePrice({
                dateStr: next.dateStr,
                timeStr: next.timeStr,
                duration: next.duration,
                lanes: next.lanes,
              });
              const h = Number(next.timeStr.split(":")[0]);
              const remaining = lanesRemainingForBlock(next.dateStr, h, next.duration, next.id);
              if (!priced.isValid || remaining < next.lanes) return;
              updateReservation(next.id, { ...next, totalCost: priced.total, ruleLabel: priced.ruleLabel });
              setEditingId(null);
            }}
            canFit={(next) => {
              const h = Number(next.timeStr.split(":")[0]);
              return lanesRemainingForBlock(next.dateStr, h, next.duration, next.id) >= next.lanes;
            }}
          />
        )}
      </section>
    </main>
  );
}

function EditPanel({
  reservation,
  onClose,
  onSave,
  canFit,
}: {
  reservation: Reservation;
  onClose: () => void;
  onSave: (r: Reservation) => void;
  canFit: (r: Reservation) => boolean;
}) {
  const [draft, setDraft] = useState<Reservation>(reservation);
  const quote = useMemo(
    () =>
      calculatePrice({
        dateStr: draft.dateStr,
        timeStr: draft.timeStr,
        duration: draft.duration,
        lanes: draft.lanes,
      }),
    [draft],
  );

  const fitsInventory = canFit(draft);

  return (
    <div className="fixed inset-0 z-40 flex items-center justify-center bg-slate-900/40 p-4">
      <div className="max-h-[92vh] w-full max-w-2xl overflow-y-auto rounded-xl bg-white p-5 shadow-xl">
        <h3 className="text-lg font-semibold text-[#002E5D]">Edit Reservation #{draft.id}</h3>
        <div className="mt-4 grid gap-3 sm:grid-cols-2">
          <label className="text-sm">Name<input value={draft.customerName} onChange={(e) => setDraft({ ...draft, customerName: e.target.value })} className="mt-1 w-full rounded border border-slate-300 px-2 py-1.5" /></label>
          <label className="text-sm">Phone<input value={draft.phone} onChange={(e) => setDraft({ ...draft, phone: e.target.value })} className="mt-1 w-full rounded border border-slate-300 px-2 py-1.5" /></label>
          <label className="text-sm">Date<input type="date" value={draft.dateStr} onChange={(e) => setDraft({ ...draft, dateStr: e.target.value })} className="mt-1 w-full rounded border border-slate-300 px-2 py-1.5" /></label>
          <label className="text-sm">Start<input type="time" value={draft.timeStr} onChange={(e) => setDraft({ ...draft, timeStr: e.target.value })} className="mt-1 w-full rounded border border-slate-300 px-2 py-1.5" /></label>
          <label className="text-sm">Duration<select value={draft.duration} onChange={(e) => setDraft({ ...draft, duration: Number(e.target.value) })} className="mt-1 w-full rounded border border-slate-300 px-2 py-1.5">{[1, 2, 3, 4].map((h) => <option key={h} value={h}>{h}</option>)}</select></label>
          <label className="text-sm">Lanes<input type="number" min={1} max={15} value={draft.lanes} onChange={(e) => setDraft({ ...draft, lanes: Math.max(1, Math.min(15, Number(e.target.value) || 1)) })} className="mt-1 w-full rounded border border-slate-300 px-2 py-1.5" /></label>
          <label className="text-sm">Status<select value={draft.status} onChange={(e) => setDraft({ ...draft, status: e.target.value as ReservationStatus })} className="mt-1 w-full rounded border border-slate-300 px-2 py-1.5">{["Pending", "Confirmed", "Checked-In", "Cancelled"].map((s) => <option key={s}>{s}</option>)}</select></label>
          <label className="text-sm sm:col-span-2">Internal Notes<textarea value={draft.internalNotes} onChange={(e) => setDraft({ ...draft, internalNotes: e.target.value })} rows={3} className="mt-1 w-full rounded border border-slate-300 px-2 py-1.5" /></label>
        </div>

        <div className="mt-3 rounded border border-slate-200 bg-slate-50 p-3 text-sm">
          <p className="font-semibold text-[#002E5D]">Updated Total Cost: {fmtMoney(quote.total)}</p>
          {!quote.isValid && <p className="mt-1 text-red-700">Policy violation in updated values.</p>}
          {!fitsInventory && <p className="mt-1 text-red-700">Not enough lane inventory for updated time block.</p>}
        </div>

        <div className="mt-4 flex justify-end gap-2">
          <button onClick={onClose} className="rounded border border-slate-300 px-3 py-1.5 text-sm">Cancel</button>
          <button onClick={() => onSave(draft)} disabled={!quote.isValid || !fitsInventory} className={`rounded px-3 py-1.5 text-sm font-semibold text-white ${quote.isValid && fitsInventory ? "bg-[#002E5D] hover:bg-[#003b77]" : "bg-slate-400"}`}>Save</button>
        </div>
      </div>
    </div>
  );
}
