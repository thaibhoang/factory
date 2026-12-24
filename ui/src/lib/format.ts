import { useEffect, useState } from "react"

const DATE_TIME = new Intl.DateTimeFormat("vi-VN", { dateStyle: "short", timeStyle: "short" })
const USD = new Intl.NumberFormat("vi-VN", { style: "currency", currency: "USD" })

/** How long ago `iso` was. */
export function age(iso: string, now: number): string {
  const minutes = Math.floor((now - Date.parse(iso)) / 60_000)
  if (!(minutes >= 1)) return "vừa xong"
  if (minutes < 60) return `${minutes} phút trước`
  const hours = Math.floor(minutes / 60)
  return hours < 24 ? `${hours} giờ trước` : `${Math.floor(hours / 24)} ngày trước`
}

export function dateTime(iso: string): string {
  const time = Date.parse(iso)
  return Number.isNaN(time) ? iso : DATE_TIME.format(time)
}

/** A time still to wait, in seconds. */
export function wait(seconds: number): string {
  const s = Math.max(0, Math.ceil(seconds))
  const minutes = Math.floor(s / 60)
  if (!minutes) return `${s} giây`
  return s % 60 ? `${minutes} phút ${s % 60} giây` : `${minutes} phút`
}

export function usd(amount: number): string {
  return USD.format(amount)
}

/** FEAT-003 for FEAT-003 or T-003-01; null for anything else. */
export function featureOf(subject: string): string | null {
  if (/^FEAT-\d{3,}$/.test(subject)) return subject
  const task = /^T-(\d{3,})-\d{2,}$/.exec(subject)
  return task ? `FEAT-${task[1]}` : null
}

/** The current time, renewed every `intervalMs`. */
export function useNow(intervalMs = 1000): number {
  const [now, setNow] = useState(() => Date.now())
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), intervalMs)
    return () => clearInterval(timer)
  }, [intervalMs])
  return now
}
