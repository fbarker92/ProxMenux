"use client"

import * as React from "react"
import { AppWindow, X } from "lucide-react"

import { TabsContent } from "@/components/ui/tabs"
import { useT } from "@/lib/i18n/provider"
import { cn } from "@/lib/utils"

// Dialogs (components/ui/dialog.tsx) register here while they are open, so
// one that is minimised can wait on the taskbar with everything inside it
// still mounted: a terminal or a VM console keeps its WebSocket. A tab of
// the dashboard that holds an open window stays mounted, hidden, while
// another tab is shown (KeepAliveTabsContent).

export type WindowIcon = React.ComponentType<{ className?: string }>

export interface WindowInfo {
  title: string
  icon?: WindowIcon
  minimized: boolean
  /** Whether the taskbar may close it: a dialog without its own close button decides that itself. */
  closable: boolean
  /** The dashboard tab the dialog lives in, or null outside the tabs. */
  scope: string | null
}

export interface WindowHandlers {
  restore: () => void
  close: () => void
  /** Escape pressed while a minimised window was the topmost layer. */
  escape: () => void
}

interface WindowEntry extends WindowInfo {
  id: string
  /** Increases each time the window is shown: the highest is on top. */
  shownAt: number
}

interface WindowActions {
  upsert: (id: string, info: WindowInfo, handlers: WindowHandlers) => void
  remove: (id: string) => void
  restore: (id: string) => void
  close: (id: string) => void
  forwardEscape: (fromId: string) => void
}

const WindowActionsContext = React.createContext<WindowActions | null>(null)
const WindowListContext = React.createContext<WindowEntry[]>([])
const WindowScopeContext = React.createContext<string | null>(null)

const sameInfo = (a: WindowInfo, b: WindowInfo) =>
  a.title === b.title && a.icon === b.icon && a.minimized === b.minimized
  && a.closable === b.closable && a.scope === b.scope

export function WindowManagerProvider({ children }: { children: React.ReactNode }) {
  const [windows, setWindows] = React.useState<WindowEntry[]>([])
  const windowsRef = React.useRef(windows)
  const handlersRef = React.useRef(new Map<string, WindowHandlers>())
  const shownCounter = React.useRef(0)

  React.useEffect(() => {
    windowsRef.current = windows
  }, [windows])

  const actions = React.useMemo<WindowActions>(() => ({
    upsert: (id, info, handlers) => {
      handlersRef.current.set(id, handlers)
      setWindows((previous) => {
        const index = previous.findIndex((w) => w.id === id)
        const old = index === -1 ? null : previous[index]
        if (old && sameInfo(old, info)) return previous
        const shown = !info.minimized && (!old || old.minimized)
        const entry: WindowEntry = { ...info, id, shownAt: shown ? ++shownCounter.current : old?.shownAt ?? 0 }
        if (!old) return [...previous, entry]
        const next = previous.slice()
        next[index] = entry
        return next
      })
    },
    remove: (id) => {
      handlersRef.current.delete(id)
      setWindows((previous) => previous.some((w) => w.id === id) ? previous.filter((w) => w.id !== id) : previous)
    },
    restore: (id) => handlersRef.current.get(id)?.restore(),
    close: (id) => handlersRef.current.get(id)?.close(),
    // Only the topmost layer hears Escape: when that is a minimised window,
    // the window shown on top of the others gets it instead.
    forwardEscape: (fromId) => {
      const top = windowsRef.current
        .filter((w) => !w.minimized && w.id !== fromId)
        .sort((a, b) => b.shownAt - a.shownAt)[0]
      if (top) handlersRef.current.get(top.id)?.escape()
    },
  }), [])

  return (
    <WindowActionsContext.Provider value={actions}>
      <WindowListContext.Provider value={windows}>{children}</WindowListContext.Provider>
    </WindowActionsContext.Provider>
  )
}

/** Null outside a WindowManagerProvider: dialogs there cannot be minimised. */
export function useWindowActions() {
  return React.useContext(WindowActionsContext)
}

export function useWindowScope() {
  return React.useContext(WindowScopeContext)
}

/** Whether any window opened inside the given tab is still open. */
export function useWindowsInScope() {
  const windows = React.useContext(WindowListContext)
  return React.useCallback((scope: string) => windows.some((w) => w.scope === scope), [windows])
}

/**
 * A dashboard tab that stays mounted, hidden, while one of its dialogs is
 * open: switching tabs would otherwise unmount a minimised terminal.
 */
export const KeepAliveTabsContent = React.forwardRef<
  React.ElementRef<typeof TabsContent>,
  React.ComponentPropsWithoutRef<typeof TabsContent> & { scope?: string }
>(({ value, scope = value, className, children, forceMount, ...props }, ref) => {
  const hasWindows = useWindowsInScope()
  const keep = forceMount || hasWindows(scope)
  return (
    <TabsContent
      ref={ref}
      value={value}
      forceMount={keep || undefined}
      className={cn(className, "data-[state=inactive]:hidden")}
      {...props}
    >
      <WindowScopeContext.Provider value={scope}>{children}</WindowScopeContext.Provider>
    </TabsContent>
  )
})
KeepAliveTabsContent.displayName = "KeepAliveTabsContent"

/** The bar of minimised windows along the bottom of the page. */
export function WindowTaskbar() {
  const t = useT()
  const actions = useWindowActions()
  const windows = React.useContext(WindowListContext)
  const minimized = windows.filter((w) => w.minimized)
  if (!actions || minimized.length === 0) return null

  return (
    <>
      {/* Room at the end of the page, so the bar never covers its last lines. */}
      <div aria-hidden className="h-14" />
      <nav
        aria-label={t("windows.taskbar")}
        className="fixed inset-x-0 bottom-0 z-40 border-t border-border bg-background/95 pb-[env(safe-area-inset-bottom)] backdrop-blur supports-[backdrop-filter]:bg-background/80"
      >
        <ul className="flex items-center gap-2 overflow-x-auto px-3 py-2 lg:px-[clamp(20px,2.2vw,32px)]">
          {minimized.map((w) => {
            const Icon = w.icon ?? AppWindow
            return (
              <li key={w.id} className="flex shrink-0 items-center rounded-md border border-border bg-card text-sm shadow-sm">
                <button
                  type="button"
                  onClick={() => actions.restore(w.id)}
                  title={t("windows.restore", { title: w.title })}
                  className={cn(
                    "flex max-w-[16rem] items-center gap-2 py-1.5 pl-3 transition-colors hover:bg-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring",
                    w.closable ? "rounded-l-md pr-2" : "rounded-md pr-3",
                  )}
                >
                  <Icon className="h-4 w-4 shrink-0 text-blue-500" />
                  <span className="truncate">{w.title}</span>
                </button>
                {w.closable && (
                  <button
                    type="button"
                    onClick={() => actions.close(w.id)}
                    aria-label={t("windows.close", { title: w.title })}
                    title={t("windows.close", { title: w.title })}
                    className="self-stretch rounded-r-md border-l border-border px-2 text-muted-foreground transition-colors hover:bg-muted hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                  >
                    <X className="h-3.5 w-3.5" />
                  </button>
                )}
              </li>
            )
          })}
        </ul>
      </nav>
    </>
  )
}
