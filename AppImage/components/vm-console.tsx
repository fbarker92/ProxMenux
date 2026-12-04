"use client"

// The console of a QEMU VM: noVNC in the same frame as the LXC terminal
// (lxc-terminal-modal.tsx), as a resizable dialog or on a tab of its own.
// lib/vm-console.ts opens the session; the backend carries the RFB stream to
// `qm vncproxy` on the VM's node.

import type React from "react"
import type RFB from "@novnc/novnc"
import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react"
import {
  Activity,
  AlertTriangle,
  ArrowDown,
  ArrowLeft,
  ArrowRight,
  ArrowUp,
  ChevronDown,
  Clipboard,
  CornerDownLeft,
  ExternalLink,
  GripHorizontal,
  Keyboard,
  Loader2,
  Maximize,
  Minimize,
  MonitorPlay,
  RefreshCw,
  Scaling,
  X,
} from "lucide-react"
import { Dialog, DialogContent, DialogDescription, DialogMinimize, DialogTitle } from "@/components/ui/dialog"
import { Button } from "@/components/ui/button"
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu"
import { pasteFromClipboard } from "@/lib/terminal-clipboard"
import {
  CONSOLE_ERRORS,
  consoleTabUrl,
  consoleWebSocketUrl,
  downloadSpiceFile,
  openConsoleSession,
  sendCombo,
  typeText,
  type KeyName,
  type VmConsoleSession,
} from "@/lib/vm-console"
import { useT } from "@/lib/i18n/provider"

type Status = "connecting" | "online" | "offline"
type Translate = ReturnType<typeof useT>

const COMBOS: { label: string; keys: KeyName[] }[] = [
  { label: "Ctrl+Alt+Del", keys: ["Control", "Alt", "Delete"] },
  { label: "Ctrl+Alt+Backspace", keys: ["Control", "Alt", "BackSpace"] },
  { label: "Ctrl+Alt+F1", keys: ["Control", "Alt", "F1"] },
  { label: "Ctrl+Alt+F2", keys: ["Control", "Alt", "F2"] },
  { label: "Ctrl+Alt+F7", keys: ["Control", "Alt", "F7"] },
  { label: "Ctrl+C", keys: ["Control", "C"] },
  { label: "Ctrl+D", keys: ["Control", "D"] },
  { label: "Super", keys: ["Super"] },
]

const headerButton = "h-8 gap-2 disabled:opacity-50"
const blueButton = `${headerButton} bg-blue-600/20 hover:bg-blue-600/30 border-blue-600/50 text-blue-400`
const yellowButton = `${headerButton} bg-yellow-600/20 hover:bg-yellow-600/30 border-yellow-600/50 text-yellow-400`
const purpleButton = `${headerButton} bg-purple-600/20 hover:bg-purple-600/30 border-purple-600/50 text-purple-400`
const zincButton = `${headerButton} bg-zinc-600/20 hover:bg-zinc-600/30 border-zinc-600/50 text-zinc-300`
const mobileKey = "h-8 px-2 text-xs bg-zinc-800 border-zinc-700 text-zinc-300"
const mobileArrow = "h-8 w-8 p-0 bg-zinc-800 border-zinc-700"

function consoleError(t: Translate, err: unknown): string {
  const body = (err as { body?: { error?: string; detail?: string } } | null)?.body
  const code = body?.error
  if (code && (CONSOLE_ERRORS as readonly string[]).includes(code)) {
    return t(`vmConsole.errors.${code}`, { detail: body?.detail || "" })
  }
  return err instanceof Error ? err.message : String(err)
}

function useDeviceClass() {
  const [isTouchSized, setIsTouchSized] = useState(false)
  useEffect(() => {
    const check = () => setIsTouchSized(window.innerWidth < 1024)
    check()
    window.addEventListener("resize", check)
    return () => window.removeEventListener("resize", check)
  }, [])
  return isTouchSized
}

/** One noVNC connection to the VM while `active`; `reconnect` opens another. */
function useVncConsole(vmid: number, active: boolean) {
  const t = useT()
  const tRef = useRef(t)
  const screenRef = useRef<HTMLDivElement>(null)
  const rfbRef = useRef<RFB | null>(null)
  const scaleRef = useRef(true)
  const [status, setStatus] = useState<Status>("connecting")
  const [error, setError] = useState<string | null>(null)
  const [info, setInfo] = useState<Pick<VmConsoleSession, "display" | "spice"> | null>(null)
  const [scaled, setScaled] = useState(true)
  const [attempt, setAttempt] = useState(0)
  // The guest's resolution: noVNC sizes its canvas to the framebuffer.
  const [fbSize, setFbSize] = useState<{ width: number; height: number } | null>(null)

  useEffect(() => {
    tRef.current = t
  }, [t])

  useEffect(() => {
    if (!active) return
    let cancelled = false
    let ended = false
    let rfb: RFB | null = null
    let socket: WebSocket | null = null
    let sizeObserver: MutationObserver | null = null
    setStatus("connecting")
    setError(null)

    const fail = (message: string) => {
      if (cancelled) return
      setStatus("offline")
      setError(message)
    }

    const start = async () => {
      const session = await openConsoleSession(vmid)
      if (cancelled) return
      setInfo({ display: session.display, spice: session.spice })
      const [{ default: RFBClient }, url] = await Promise.all([
        import("@novnc/novnc"),
        consoleWebSocketUrl(vmid, session.session),
      ])
      const target = screenRef.current
      if (cancelled || !target) return

      // The close reason carries what `qm vncproxy` said when it failed.
      let closeReason = ""
      socket = new WebSocket(url)
      socket.binaryType = "arraybuffer"
      socket.addEventListener("close", (event) => { closeReason = event.reason })

      const client = new RFBClient(target, socket, { credentials: { password: session.password } })
      client.scaleViewport = scaleRef.current
      client.background = "#000000"
      rfb = client
      rfbRef.current = client

      // noVNC has no event for a new guest resolution; its canvas's width
      // and height attributes follow the framebuffer (scaling uses CSS).
      const readSize = () => {
        const canvas = target.querySelector("canvas")
        if (!canvas || canvas.width <= 0 || canvas.height <= 0 || cancelled) return
        setFbSize((previous) => previous && previous.width === canvas.width && previous.height === canvas.height
          ? previous
          : { width: canvas.width, height: canvas.height })
      }
      sizeObserver = new MutationObserver(readSize)
      sizeObserver.observe(target, { subtree: true, childList: true, attributes: true, attributeFilter: ["width", "height"] })

      client.addEventListener("connect", () => {
        if (cancelled) return
        setStatus("online")
        setError(null)
        client.focus({ preventScroll: true })
      })
      client.addEventListener("credentialsrequired", () => {
        client.sendCredentials({ password: session.password })
      })
      client.addEventListener("securityfailure", (event) => {
        const reason = (event as CustomEvent<{ reason?: string }>).detail?.reason
        fail(reason || tRef.current("vmConsole.errors.authFailed"))
      })
      client.addEventListener("disconnect", (event) => {
        ended = true
        if (rfbRef.current === client) rfbRef.current = null
        if (cancelled) return
        const clean = (event as CustomEvent<{ clean?: boolean }>).detail?.clean
        setStatus("offline")
        setError((previous) => previous ?? (closeReason || (clean ? null : tRef.current("vmConsole.errors.lost"))))
      })
    }

    start().catch((err) => fail(consoleError(tRef.current, err)))

    return () => {
      cancelled = true
      sizeObserver?.disconnect()
      if (rfbRef.current === rfb) rfbRef.current = null
      try {
        // An RFB client that already disconnected refuses a second one.
        if (!ended) rfb?.disconnect()
      } catch {
        // Already closed.
      }
      if (socket && socket.readyState < WebSocket.CLOSING) socket.close()
    }
  }, [active, vmid, attempt])

  const toggleScale = useCallback(() => {
    const next = !scaleRef.current
    scaleRef.current = next
    setScaled(next)
    if (rfbRef.current) rfbRef.current.scaleViewport = next
  }, [])

  const send = useCallback((keys: KeyName[]) => {
    sendCombo(rfbRef.current, keys)
    rfbRef.current?.focus({ preventScroll: true })
  }, [])

  const typeClipboard = useCallback(async () => {
    await pasteFromClipboard((text) => typeText(rfbRef.current, text))
    rfbRef.current?.focus({ preventScroll: true })
  }, [])

  const reconnect = useCallback(() => setAttempt((value) => value + 1), [])

  return { screenRef, status, error, info, scaled, fbSize, toggleScale, send, typeClipboard, reconnect }
}

type VncConsole = ReturnType<typeof useVncConsole>

function KeysMenu({ console: c, trigger, align = "end" }: {
  console: VncConsole
  trigger: React.ReactNode
  align?: "start" | "end"
}) {
  const t = useT()
  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>{trigger}</DropdownMenuTrigger>
      <DropdownMenuContent align={align} className="w-56">
        <DropdownMenuLabel className="text-xs text-muted-foreground">{t("vmConsole.sendKeys")}</DropdownMenuLabel>
        <DropdownMenuSeparator />
        {COMBOS.map((combo) => (
          <DropdownMenuItem key={combo.label} onSelect={() => c.send(combo.keys)}>
            <span className="font-mono text-xs">{combo.label}</span>
          </DropdownMenuItem>
        ))}
        <DropdownMenuSeparator />
        <DropdownMenuLabel className="text-xs text-muted-foreground">{t("scriptTerminal.clipboard")}</DropdownMenuLabel>
        <DropdownMenuItem onSelect={() => { void c.typeClipboard() }}>
          <Clipboard className="h-3.5 w-3.5 mr-2" />
          <span className="text-xs">{t("vmConsole.typeClipboard")}</span>
        </DropdownMenuItem>
      </DropdownMenuContent>
    </DropdownMenu>
  )
}

/** The header's buttons: keys, scaling, SPICE, and a new tab or full screen. */
function ConsoleActions({ console: c, vmid, extra, onNotice }: {
  console: VncConsole
  vmid: number
  extra: React.ReactNode
  onNotice: (message: string) => void
}) {
  const t = useT()
  const online = c.status === "online"
  const [spiceBusy, setSpiceBusy] = useState(false)

  const openSpice = async () => {
    setSpiceBusy(true)
    try {
      await downloadSpiceFile(vmid)
    } catch (err) {
      onNotice(t("vmConsole.spiceFailed", { message: consoleError(t, err) }))
    } finally {
      setSpiceBusy(false)
    }
  }

  return (
    <div className="flex gap-2">
      <KeysMenu console={c} trigger={
        <Button variant="outline" size="sm" disabled={!online} className={blueButton}>
          <Keyboard className="h-4 w-4" />
          <span className="hidden sm:inline">{t("vmConsole.keys")}</span>
        </Button>
      } />
      <Button
        onClick={c.toggleScale}
        variant="outline"
        size="sm"
        disabled={!online}
        className={yellowButton}
        title={t(c.scaled ? "vmConsole.scaleFitHint" : "vmConsole.scaleNoneHint")}
      >
        <Scaling className="h-4 w-4" />
        <span className="hidden sm:inline">{t(c.scaled ? "vmConsole.scaleFit" : "vmConsole.scaleNone")}</span>
      </Button>
      {c.info?.spice && (
        <Button
          onClick={() => { void openSpice() }}
          variant="outline"
          size="sm"
          disabled={spiceBusy}
          className={purpleButton}
          title={t("vmConsole.spiceHint")}
        >
          {spiceBusy ? <Loader2 className="h-4 w-4 animate-spin" /> : <MonitorPlay className="h-4 w-4" />}
          <span className="hidden sm:inline">SPICE</span>
        </Button>
      )}
      {extra}
    </div>
  )
}

function ConsoleScreen({ console: c, notice, boxRef }: {
  console: VncConsole
  notice: string | null
  boxRef?: React.Ref<HTMLDivElement>
}) {
  const t = useT()
  const hint = c.status === "online" && c.info && (c.info.display === "serial" || c.info.display === "none")
    ? t(c.info.display === "serial" ? "vmConsole.serialDisplay" : "vmConsole.noDisplay")
    : null
  const banner = notice || hint
  return (
    <div ref={boxRef} className="relative flex-1 overflow-hidden bg-black" style={{ minHeight: "200px" }}>
      <div ref={c.screenRef} className="absolute inset-0" />
      {banner && (
        <div className="pointer-events-none absolute left-1/2 top-2 z-10 max-w-[90%] -translate-x-1/2 rounded border border-amber-600/50 bg-zinc-900/90 px-3 py-1.5 text-xs text-amber-300">
          {banner}
        </div>
      )}
      {c.status !== "online" && (
        <div className="absolute inset-0 flex flex-col items-center justify-center gap-3 bg-black/80 px-6 text-center">
          {c.status === "connecting" ? (
            <>
              <Loader2 className="h-6 w-6 animate-spin text-zinc-400" />
              <p className="text-sm text-zinc-400">{t("vmConsole.connecting")}</p>
            </>
          ) : (
            <>
              <AlertTriangle className={`h-6 w-6 ${c.error ? "text-red-400" : "text-zinc-400"}`} />
              <p className="max-w-md text-sm text-zinc-300">{c.error || t("vmConsole.disconnected")}</p>
              <Button
                onClick={c.reconnect}
                variant="outline"
                size="sm"
                className={blueButton}
              >
                <RefreshCw className="h-4 w-4" />
                {t("vmConsole.reconnect")}
              </Button>
            </>
          )}
        </div>
      )}
    </div>
  )
}

function MobileControls({ console: c }: { console: VncConsole }) {
  return (
    <div className="px-2 py-2 bg-zinc-900 border-t border-zinc-800">
      <div className="flex items-center justify-center gap-1.5">
        <Button variant="outline" size="sm" onClick={() => c.send(["Escape"])} className={mobileKey}>ESC</Button>
        <Button variant="outline" size="sm" onClick={() => c.send(["Tab"])} className={mobileKey}>TAB</Button>
        <Button variant="outline" size="sm" onClick={() => c.send(["Up"])} className={mobileArrow}>
          <ArrowUp className="h-4 w-4" />
        </Button>
        <Button variant="outline" size="sm" onClick={() => c.send(["Down"])} className={mobileArrow}>
          <ArrowDown className="h-4 w-4" />
        </Button>
        <Button variant="outline" size="sm" onClick={() => c.send(["Left"])} className={mobileArrow}>
          <ArrowLeft className="h-4 w-4" />
        </Button>
        <Button variant="outline" size="sm" onClick={() => c.send(["Right"])} className={mobileArrow}>
          <ArrowRight className="h-4 w-4" />
        </Button>
        <Button
          variant="outline"
          size="sm"
          onClick={() => c.send(["Enter"])}
          className="h-8 px-2 text-xs bg-blue-600/20 border-blue-600/50 text-blue-400 hover:bg-blue-600/30"
        >
          <CornerDownLeft className="h-4 w-4 mr-1" />
          Enter
        </Button>
        <KeysMenu console={c} trigger={
          <Button variant="outline" size="sm" className={`${mobileKey} gap-1`}>
            Ctrl
            <ChevronDown className="h-3 w-3" />
          </Button>
        } />
      </div>
    </div>
  )
}

function StatusBar({ console: c, onClose }: { console: VncConsole; onClose: () => void }) {
  const t = useT()
  return (
    <div className="flex items-center justify-between px-4 py-2 bg-zinc-900 border-t border-zinc-800">
      <div className="flex items-center gap-3">
        <Activity className="h-5 w-5 text-blue-500" />
        <div
          className={`w-2 h-2 rounded-full ${
            c.status === "online"
              ? "bg-green-500"
              : c.status === "connecting"
                ? "bg-yellow-500 animate-pulse"
                : "bg-red-500"
          }`}
        />
        <span className="text-xs text-zinc-400">{t(`scriptTerminal.${c.status}`)}</span>
      </div>
      <Button
        onClick={onClose}
        variant="outline"
        size="sm"
        className="h-8 gap-2 bg-red-600/20 hover:bg-red-600/30 border-red-600/50 text-red-400"
      >
        <X className="h-4 w-4" />
        <span className="hidden sm:inline">{t("actions.close")}</span>
      </Button>
    </div>
  )
}

function useNotice() {
  const [notice, setNotice] = useState<string | null>(null)
  useEffect(() => {
    if (!notice) return
    const timer = setTimeout(() => setNotice(null), 8000)
    return () => clearTimeout(timer)
  }, [notice])
  return [notice, setNotice] as const
}

export function VmConsoleModal({ open, onClose, vmid, vmName, restoreKey }: {
  open: boolean
  onClose: () => void
  vmid: number
  vmName: string
  /** Changes when the console is asked for again, to bring it back from the taskbar. */
  restoreKey?: unknown
}) {
  const t = useT()
  const c = useVncConsole(vmid, open)
  const showMobileControls = useDeviceClass()
  const [notice, setNotice] = useNotice()
  const [modalHeight, setModalHeight] = useState(600)
  const [isResizing, setIsResizing] = useState(false)
  const contentRef = useRef<HTMLDivElement>(null)
  const screenBoxRef = useRef<HTMLDivElement>(null)
  // The height of everything around the screen: bars, header, status.
  const [chrome, setChrome] = useState(0)
  const [windowWidth, setWindowWidth] = useState(1024)

  useEffect(() => {
    const read = () => setWindowWidth(window.innerWidth)
    read()
    window.addEventListener("resize", read)
    return () => window.removeEventListener("resize", read)
  }, [])

  useLayoutEffect(() => {
    const content = contentRef.current
    const screen = screenBoxRef.current
    if (!content || !screen) return
    const measured = content.offsetHeight - screen.offsetHeight
    if (measured > 0 && Math.abs(measured - chrome) > 1) setChrome(measured)
  })

  // The dialog takes the guest's aspect ratio: its width follows the height
  // chosen with the bar, up to 95% of the window, where the height stops
  // too, so the screen has no bars either way.
  let dialogHeight = modalHeight
  let dialogWidth: number | null = null
  if (c.fbSize && chrome > 0) {
    const aspect = c.fbSize.width / c.fbSize.height
    const maxWidth = windowWidth * 0.95
    const minWidth = Math.min(520, maxWidth)
    dialogWidth = (modalHeight - chrome) * aspect
    if (dialogWidth > maxWidth) {
      dialogWidth = maxWidth
      dialogHeight = Math.round(chrome + maxWidth / aspect)
    }
    dialogWidth = Math.round(Math.max(minWidth, dialogWidth))
  }

  const handleResizeStart = useCallback((e: React.MouseEvent | React.TouchEvent) => {
    e.preventDefault()
    setIsResizing(true)
  }, [])

  useEffect(() => {
    if (!isResizing) return
    const handleMove = (e: MouseEvent | TouchEvent) => {
      const clientY = "touches" in e ? e.touches[0].clientY : e.clientY
      const windowHeight = window.innerHeight
      setModalHeight(Math.max(300, Math.min(windowHeight - 100, windowHeight - clientY - 20)))
    }
    const handleEnd = () => setIsResizing(false)
    document.addEventListener("mousemove", handleMove)
    document.addEventListener("mouseup", handleEnd)
    document.addEventListener("touchmove", handleMove)
    document.addEventListener("touchend", handleEnd)
    return () => {
      document.removeEventListener("mousemove", handleMove)
      document.removeEventListener("mouseup", handleEnd)
      document.removeEventListener("touchmove", handleMove)
      document.removeEventListener("touchend", handleEnd)
    }
  }, [isResizing])

  const openInNewTab = () => {
    window.open(consoleTabUrl(vmid, vmName), "_blank")
    onClose()
  }

  return (
    <Dialog open={open} onOpenChange={(next) => !next && onClose()} restoreKey={restoreKey}>
      <DialogContent
        ref={contentRef}
        className="max-w-4xl w-[95vw] p-0 gap-0 bg-black border-border overflow-hidden flex flex-col"
        style={dialogWidth === null
          ? { height: `${dialogHeight}px` }
          : { height: `${dialogHeight}px`, width: `${dialogWidth}px`, maxWidth: "95vw" }}
        hideClose
        taskbarTitle={t("vmConsole.title", { name: vmName, id: vmid })}
        taskbarIcon={MonitorPlay}
        // Escape belongs to the VM while its screen has the keyboard.
        onEscapeKeyDown={(e) => {
          if (c.screenRef.current?.contains(document.activeElement)) e.preventDefault()
        }}
      >
        <DialogDescription className="sr-only">{t("vmConsole.description")}</DialogDescription>
        <div
          className="h-3 w-full cursor-ns-resize flex items-center justify-center bg-zinc-900 hover:bg-zinc-800 transition-colors touch-none"
          onMouseDown={handleResizeStart}
          onTouchStart={handleResizeStart}
        >
          <GripHorizontal className="h-4 w-4 text-zinc-500" />
        </div>

        <div className="flex items-center justify-between gap-2 px-4 py-2 bg-zinc-900 border-b border-zinc-800">
          <DialogTitle className="truncate text-sm font-medium text-white">
            {t("vmConsole.title", { name: vmName, id: vmid })}
          </DialogTitle>
          <ConsoleActions console={c} vmid={vmid} onNotice={setNotice} extra={<>
            <Button onClick={openInNewTab} variant="outline" size="sm" className={zincButton} title={t("vmConsole.newTabHint")}>
              <ExternalLink className="h-4 w-4" />
              <span className="hidden sm:inline">{t("vmConsole.newTab")}</span>
            </Button>
            {/* The console keeps its connection on the taskbar. */}
            <Button asChild variant="outline" size="sm" className={zincButton}>
              <DialogMinimize />
            </Button>
          </>} />
        </div>

        <ConsoleScreen console={c} notice={notice} boxRef={screenBoxRef} />
        {showMobileControls && <MobileControls console={c} />}
        <StatusBar console={c} onClose={onClose} />
      </DialogContent>
    </Dialog>
  )
}

interface KeyboardLock {
  lock?: (keys?: string[]) => Promise<void>
  unlock?: () => void
}

/** The console filling a tab of its own (app/page.tsx, `?console=<vmid>`). */
export function VmConsolePage({ vmid, vmName }: { vmid: number; vmName: string }) {
  const t = useT()
  const c = useVncConsole(vmid, true)
  const showMobileControls = useDeviceClass()
  const [notice, setNotice] = useNotice()
  const rootRef = useRef<HTMLDivElement>(null)
  const [fullscreen, setFullscreen] = useState(false)

  useEffect(() => {
    document.title = t("vmConsole.title", { name: vmName, id: vmid })
  }, [t, vmName, vmid])

  useEffect(() => {
    // In full screen, Chromium can hand Escape and system shortcuts to the
    // VM too; holding Escape still leaves full screen.
    const keyboard = (navigator as Navigator & { keyboard?: KeyboardLock }).keyboard
    const onChange = () => {
      const active = document.fullscreenElement !== null
      setFullscreen(active)
      if (active) keyboard?.lock?.().catch(() => undefined)
      else keyboard?.unlock?.()
    }
    document.addEventListener("fullscreenchange", onChange)
    return () => document.removeEventListener("fullscreenchange", onChange)
  }, [])

  const toggleFullscreen = async () => {
    try {
      if (document.fullscreenElement) await document.exitFullscreen()
      else await rootRef.current?.requestFullscreen()
    } catch {
      setNotice(t("vmConsole.fullscreenUnavailable"))
    }
  }

  return (
    <div ref={rootRef} className="fixed inset-0 flex flex-col bg-black text-white">
      <div className="flex items-center justify-between gap-2 px-4 py-2 bg-zinc-900 border-b border-zinc-800">
        <h1 className="truncate text-sm font-medium text-white">
          {t("vmConsole.title", { name: vmName, id: vmid })}
        </h1>
        <ConsoleActions console={c} vmid={vmid} onNotice={setNotice} extra={
          <Button onClick={() => { void toggleFullscreen() }} variant="outline" size="sm" className={zincButton}>
            {fullscreen ? <Minimize className="h-4 w-4" /> : <Maximize className="h-4 w-4" />}
            <span className="hidden sm:inline">{t(fullscreen ? "vmConsole.exitFullscreen" : "vmConsole.fullscreen")}</span>
          </Button>
        } />
      </div>
      <ConsoleScreen console={c} notice={notice} />
      {showMobileControls && <MobileControls console={c} />}
      <StatusBar console={c} onClose={() => window.close()} />
    </div>
  )
}
