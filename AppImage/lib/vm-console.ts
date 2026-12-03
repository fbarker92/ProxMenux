/**
 * The console of a QEMU VM: noVNC over the Monitor's own WebSocket.
 *
 * Opening one takes two steps, as a terminal does: a POST that checks the VM
 * and returns a one-use session with the VNC password, then a WebSocket that
 * needs the session and a terminal ticket. The backend carries the RFB stream
 * to `qm vncproxy` on the VM's node (AppImage/scripts/vm_console.py).
 */

import { API_PORT, fetchApi } from "@/lib/api-config"
import { getTicketedWsUrl } from "@/lib/terminal-ws"

export type VmDisplay = "vnc" | "spice" | "serial" | "none"

export interface VmConsoleSession {
  session: string
  password: string
  node: string
  display: VmDisplay
  spice: boolean
}

/** The codes the backend answers with, as their i18n keys know them. */
export const CONSOLE_ERRORS = [
  "not_running", "not_found", "not_a_vm", "node_offline", "node_unreachable",
  "cluster_state_unavailable", "proxmox_unavailable", "proxmox_refused", "invalid_proxy",
] as const

export function openConsoleSession(vmid: number): Promise<VmConsoleSession> {
  return fetchApi<VmConsoleSession>(`/api/vms/${vmid}/console/vnc`, { method: "POST" })
}

export async function consoleWebSocketUrl(vmid: number, session: string): Promise<string> {
  const path = `/ws/vnc/${vmid}?session=${encodeURIComponent(session)}`
  const { protocol, hostname, port } = window.location
  const wsProtocol = protocol === "https:" ? "wss:" : "ws:"
  const isStandardPort = port === "" || port === "80" || port === "443"
  const base = isStandardPort ? `${wsProtocol}//${hostname}` : `${wsProtocol}//${hostname}:${API_PORT}`
  return getTicketedWsUrl(`${base}${path}`)
}

/** Download the virt-viewer file of a SPICE display. virt-viewer reaches
 * Proxmox's spiceproxy (port 3128) at the host this page was opened from. */
export async function downloadSpiceFile(vmid: number): Promise<void> {
  const { file, filename } = await fetchApi<{ file: string; filename: string }>(
    `/api/vms/${vmid}/console/spice`,
    { method: "POST", body: JSON.stringify({ proxy: window.location.hostname }) },
  )
  const url = URL.createObjectURL(new Blob([file], { type: "application/x-virt-viewer" }))
  const link = document.createElement("a")
  link.href = url
  link.download = filename
  document.body.appendChild(link)
  link.click()
  link.remove()
  setTimeout(() => URL.revokeObjectURL(url), 1000)
}

/** The address of the console on a tab of its own (app/page.tsx). */
export function consoleTabUrl(vmid: number, name: string): string {
  const params = new URLSearchParams({ console: String(vmid), name })
  return `${window.location.pathname}?${params.toString()}`
}

/** The console asked for in this tab's address, if any. */
export function consoleFromLocation(): { vmid: number; name: string } | null {
  if (typeof window === "undefined") return null
  const params = new URLSearchParams(window.location.search)
  const vmid = Number(params.get("console"))
  if (!Number.isInteger(vmid) || vmid <= 0 || vmid >= 1_000_000_000) return null
  return { vmid, name: params.get("name") || `VM ${vmid}` }
}

/** X11 keysyms and DOM key codes of the keys the console can send. */
export const KEY = {
  Escape: [0xff1b, "Escape"],
  Tab: [0xff09, "Tab"],
  Enter: [0xff0d, "Enter"],
  BackSpace: [0xff08, "Backspace"],
  Delete: [0xffff, "Delete"],
  Left: [0xff51, "ArrowLeft"],
  Up: [0xff52, "ArrowUp"],
  Right: [0xff53, "ArrowRight"],
  Down: [0xff54, "ArrowDown"],
  Control: [0xffe3, "ControlLeft"],
  Alt: [0xffe9, "AltLeft"],
  Super: [0xffeb, "MetaLeft"],
  F1: [0xffbe, "F1"],
  F2: [0xffbf, "F2"],
  F7: [0xffc4, "F7"],
  C: [0x0063, "KeyC"],
  D: [0x0064, "KeyD"],
} as const satisfies Record<string, readonly [number, string]>

export type KeyName = keyof typeof KEY

interface KeySender {
  sendKey(keysym: number, code: string | null, down?: boolean): void
}

/** Press the keys of a combination in order and release them in reverse. */
export function sendCombo(rfb: KeySender | null, keys: readonly KeyName[]): void {
  if (!rfb || keys.length === 0) return
  for (const name of keys) rfb.sendKey(KEY[name][0], KEY[name][1], true)
  for (const name of [...keys].reverse()) rfb.sendKey(KEY[name][0], KEY[name][1], false)
}

/** Type text into the VM key by key, for a guest without a shared clipboard.
 * Latin-1 characters are their own keysyms; others use the Unicode range
 * (0x01000000 + code point), which QEMU maps through the VM's keymap. */
export function typeText(rfb: KeySender | null, text: string): void {
  if (!rfb) return
  for (const ch of text.replace(/\r\n?/g, "\n")) {
    if (ch === "\n") { sendCombo(rfb, ["Enter"]); continue }
    if (ch === "\t") { sendCombo(rfb, ["Tab"]); continue }
    const code = ch.codePointAt(0) ?? 0
    if (code < 0x20 || code === 0x7f) continue
    rfb.sendKey(code < 0x100 ? code : 0x01000000 + code, null)
  }
}
