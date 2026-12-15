// Keep these dates in sync with taiwan_holidays_<year> in config/thresholds.yaml.
export const TAIWAN_HOLIDAYS = {
  "2026": [
    "2026-01-01",
    "2026-02-12",
    "2026-02-13",
    "2026-02-16",
    "2026-02-17",
    "2026-02-18",
    "2026-02-19",
    "2026-02-20",
    "2026-02-27",
    "2026-04-03",
    "2026-04-06",
    "2026-05-01",
    "2026-06-19",
    "2026-09-25",
    "2026-09-28",
    "2026-10-09",
    "2026-10-26",
    "2026-12-25",
  ],
  "2027": [
    "2027-01-01",
    "2027-02-02",
    "2027-02-03",
    "2027-02-04",
    "2027-02-05",
    "2027-02-08",
    "2027-02-09",
    "2027-02-10",
    "2027-03-01",
    "2027-04-05",
    "2027-04-06",
    "2027-04-30",
    "2027-06-09",
    "2027-09-15",
    "2027-09-28",
    "2027-10-11",
    "2027-10-25",
    "2027-12-24",
    "2027-12-31",
  ],
};

const taipeiDateFormatter = new Intl.DateTimeFormat("en-CA", {
  timeZone: "Asia/Taipei",
  year: "numeric",
  month: "2-digit",
  day: "2-digit",
});

export function taipeiTradeDate(timestamp) {
  const { year, month, day } = Object.fromEntries(
    taipeiDateFormatter.formatToParts(timestamp).map(({ type, value }) => [type, value]),
  );
  return `${year}-${month}-${day}`;
}

export function tradingDayStatus(tradeDate) {
  // Interpret the Taipei calendar date at UTC midnight to get its weekday.
  const weekday = new Date(`${tradeDate}T00:00:00Z`).getUTCDay();
  if (weekday === 0 || weekday === 6) return "weekend";

  const holidays = TAIWAN_HOLIDAYS[tradeDate.slice(0, 4)];
  if (!holidays) return "unknown-year";
  return holidays.includes(tradeDate) ? "holiday" : "trading-day";
}
