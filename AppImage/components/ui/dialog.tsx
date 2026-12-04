"use client"

import * as React from "react"
import * as DialogPrimitive from "@radix-ui/react-dialog"
import { Slot } from "@radix-ui/react-slot"
import { suppressOthers } from "aria-hidden"
import { RemoveScroll } from "react-remove-scroll"
import { Minus, X } from "lucide-react"

import { useWindowActions, useWindowScope, type WindowHandlers, type WindowIcon } from "@/components/window-manager"
import { useT } from "@/lib/i18n/provider"
import { cn } from "@/lib/utils"

// A dialog can be minimised to the taskbar (components/window-manager.tsx)
// and stay mounted there, so a terminal or a VM console inside it keeps its
// connection. Radix's modal mode cannot be switched off while the content
// stays mounted: it traps focus and blocks the page for as long as the
// dialog is open. So Radix runs every dialog as non-modal, and the modal
// part (backdrop, scroll lock, the rest of the page made inert) is done
// here, only while the dialog is shown.

interface DialogWindowState {
  open: boolean
  modal: boolean
  minimized: boolean
  setMinimized: (minimized: boolean) => void
  requestClose: () => void
  title: string
  setTitle: (title: string) => void
  titleOwner: React.MutableRefObject<object | null>
}

const DialogWindowContext = React.createContext<DialogWindowState | null>(null)
// Whether the minimise button of the content in hand can do anything.
const CanMinimizeContext = React.createContext(false)

function mergeRefs<T>(...refs: (React.Ref<T> | undefined)[]) {
  return (node: T | null) => {
    for (const ref of refs) {
      if (typeof ref === "function") ref(node)
      else if (ref) (ref as React.MutableRefObject<T | null>).current = node
    }
  }
}

// The control the user last pressed, so a dialog knows what opened it.
const OPENER_SELECTOR = "button, a[href], summary, label, [role=button], [role=row], [role=tab], [role=option], [role=menuitem], tr, li, [class*='cursor-pointer']"
let lastActivation: { element: Element; at: number } | null = null
let activationTracked = false

function trackActivation() {
  if (activationTracked || typeof document === "undefined") return
  activationTracked = true
  const record = (event: Event) => {
    if (event instanceof KeyboardEvent && event.key !== "Enter" && event.key !== " ") return
    const target = event.target instanceof Element ? event.target : null
    if (!target) return
    lastActivation = { element: target.closest(OPENER_SELECTOR) ?? target, at: Date.now() }
  }
  document.addEventListener("pointerdown", record, true)
  document.addEventListener("keydown", record, true)
}

function recentOpener() {
  return lastActivation && Date.now() - lastActivation.at < 2000 ? lastActivation.element : null
}

function Dialog({
  open: openProp,
  defaultOpen = false,
  onOpenChange,
  modal = true,
  restoreKey,
  children,
}: React.ComponentProps<typeof DialogPrimitive.Root> & {
  /**
   * What the dialog shows, such as the item it was opened for: when it
   * changes, a minimised dialog comes back from the taskbar to show it.
   */
  restoreKey?: unknown
}) {
  const [uncontrolledOpen, setUncontrolledOpen] = React.useState(defaultOpen)
  const open = openProp ?? uncontrolledOpen
  const [minimized, setMinimized] = React.useState(false)
  const [title, setTitle] = React.useState("")
  const titleOwner = React.useRef<object | null>(null)
  const [shownKey, setShownKey] = React.useState(restoreKey)

  // A dialog closed while minimised opens again in full, and so does one
  // asked to show something else.
  if (!open && minimized) setMinimized(false)
  if (!Object.is(restoreKey, shownKey)) {
    setShownKey(restoreKey)
    if (minimized) setMinimized(false)
  }

  // Pressing what opened the dialog again, while it waits on the taskbar,
  // brings it back: while it is open, nothing else on the page can.
  // A dialog that says what it shows (restoreKey) remembers what asked for
  // that, but not a control inside another dialog, whose meaning changes
  // with that dialog's content; and the press still reaches the page, which
  // may ask it for something else. Any other dialog keeps the press, so the
  // page does not toggle it shut or reset it.
  const keyed = restoreKey !== undefined
  React.useEffect(trackActivation, [])
  const opener = React.useRef<Element | null>(null)
  React.useLayoutEffect(() => {
    const element = open ? recentOpener() : null
    opener.current = element && keyed && element.closest("[role=dialog]") ? null : element
  }, [open, restoreKey, keyed])
  React.useEffect(() => {
    if (!open || !minimized) return
    const onClick = (event: MouseEvent) => {
      const element = opener.current
      if (!element?.isConnected || !(event.target instanceof Node) || !element.contains(event.target)) return
      if (!keyed) {
        event.preventDefault()
        event.stopPropagation()
      }
      setMinimized(false)
    }
    document.addEventListener("click", onClick, true)
    return () => document.removeEventListener("click", onClick, true)
  }, [open, minimized, keyed])

  const setOpen = React.useCallback((next: boolean) => {
    if (openProp === undefined) setUncontrolledOpen(next)
    onOpenChange?.(next)
  }, [openProp, onOpenChange])

  const value = React.useMemo<DialogWindowState>(() => ({
    open,
    modal,
    minimized: open && minimized,
    setMinimized,
    requestClose: () => setOpen(false),
    title,
    setTitle,
    titleOwner,
  }), [open, modal, minimized, setOpen, title])

  return (
    <DialogWindowContext.Provider value={value}>
      <DialogPrimitive.Root open={open} onOpenChange={setOpen} modal={false}>
        {children}
      </DialogPrimitive.Root>
    </DialogWindowContext.Provider>
  )
}

const DialogTrigger = DialogPrimitive.Trigger

const DialogPortal = DialogPrimitive.Portal

const DialogClose = DialogPrimitive.Close

const overlayClass = "fixed inset-0 z-50 bg-black/80 data-[state=open]:animate-in data-[state=closed]:animate-out data-[state=closed]:fade-out-0 data-[state=open]:fade-in-0"

// The backdrop of a shown modal dialog; it keeps the page from scrolling, as
// Radix's own overlay does, and is hidden while the dialog is minimised.
const DialogOverlay = React.forwardRef<
  HTMLDivElement,
  React.HTMLAttributes<HTMLDivElement> & { scrollShards?: HTMLElement[]; lockScroll?: boolean }
>(({ className, scrollShards, lockScroll = true, ...props }, ref) => (
  <RemoveScroll as={Slot} allowPinchZoom enabled={lockScroll} shards={scrollShards}>
    <div ref={ref} className={cn(overlayClass, className)} {...props} />
  </RemoveScroll>
))
DialogOverlay.displayName = "DialogOverlay"

type OutsideEvent = Parameters<NonNullable<DialogPrimitive.DialogContentProps["onPointerDownOutside"]>>[0]
type FocusOutsideEvent = Parameters<NonNullable<DialogPrimitive.DialogContentProps["onFocusOutside"]>>[0]

const DialogContent = React.forwardRef<
  React.ElementRef<typeof DialogPrimitive.Content>,
  React.ComponentPropsWithoutRef<typeof DialogPrimitive.Content> & {
    hideClose?: boolean
    /** False keeps the dialog off the taskbar. */
    minimizable?: boolean
    /** The taskbar's label; the DialogTitle's text otherwise. */
    taskbarTitle?: string
    taskbarIcon?: WindowIcon
  }
>(({
  className,
  children,
  hideClose,
  minimizable = true,
  taskbarTitle,
  taskbarIcon,
  onPointerDownOutside,
  onFocusOutside,
  onEscapeKeyDown,
  ...props
}, ref) => {
  const t = useT()
  const win = React.useContext(DialogWindowContext)
  const windows = useWindowActions()
  const scope = useWindowScope()
  const id = React.useId()
  const [contentEl, setContentEl] = React.useState<HTMLDivElement | null>(null)
  const [overlayEl, setOverlayEl] = React.useState<HTMLDivElement | null>(null)
  // Stable, or every render would detach and attach the node again.
  const contentRef = React.useMemo(() => mergeRefs(ref, setContentEl), [ref])

  const open = win?.open ?? false
  const modal = win?.modal ?? true
  const minimized = win?.minimized ?? false
  const shown = open && !minimized
  const canMinimize = minimizable && !!win && !!windows

  // While shown, the rest of the page is inert: no focus, no pointer, out
  // of the accessibility tree.
  React.useEffect(() => {
    if (!modal || !shown || !contentEl) return
    return suppressOthers(overlayEl ? [contentEl, overlayEl] : [contentEl])
  }, [modal, shown, contentEl, overlayEl])

  // The keyboard leaves a dialog being minimised, and comes back with it.
  const wasMinimized = React.useRef(minimized)
  React.useLayoutEffect(() => {
    if (!contentEl || wasMinimized.current === minimized) return
    wasMinimized.current = minimized
    if (minimized) {
      const active = document.activeElement
      if (active instanceof HTMLElement && contentEl.contains(active)) active.blur()
    } else {
      contentEl.focus({ preventScroll: true })
    }
  }, [minimized, contentEl])

  // The taskbar calls back through stable handlers into the latest props.
  const latest = React.useRef({ win, onEscapeKeyDown })
  React.useLayoutEffect(() => {
    latest.current = { win, onEscapeKeyDown }
  })
  const handlers = React.useMemo<WindowHandlers>(() => ({
    restore: () => latest.current.win?.setMinimized(false),
    close: () => {
      latest.current.win?.setMinimized(false)
      latest.current.win?.requestClose()
    },
    escape: () => {
      const event = new KeyboardEvent("keydown", { key: "Escape", cancelable: true })
      latest.current.onEscapeKeyDown?.(event)
      if (!event.defaultPrevented) latest.current.win?.requestClose()
    },
  }), [])

  const title = taskbarTitle || win?.title || t("windows.untitled")
  React.useEffect(() => {
    if (!windows || !canMinimize || !open) return
    windows.upsert(id, { title, icon: taskbarIcon, minimized, closable: !hideClose, scope }, handlers)
  }, [windows, canMinimize, open, id, title, taskbarIcon, minimized, hideClose, scope, handlers])
  React.useEffect(() => {
    if (!windows || !canMinimize || !open) return
    return () => windows.remove(id)
  }, [windows, canMinimize, open, id])

  const handlePointerDownOutside = (event: OutsideEvent) => {
    onPointerDownOutside?.(event)
    if (event.defaultPrevented) return
    if (minimized) return event.preventDefault()
    if (!modal) return
    // A modal dialog closes only on its own backdrop: not on another
    // dialog, a popover of its own, or a right click.
    const original = event.detail.originalEvent
    const rightClick = original.button === 2 || (original.button === 0 && original.ctrlKey)
    if (rightClick || !overlayEl || event.target !== overlayEl) event.preventDefault()
  }

  const handleFocusOutside = (event: FocusOutsideEvent) => {
    onFocusOutside?.(event)
    if (modal || minimized) event.preventDefault()
  }

  const handleEscapeKeyDown = (event: KeyboardEvent) => {
    if (minimized) {
      event.preventDefault()
      if (windows) windows.forwardEscape(id)
      return
    }
    onEscapeKeyDown?.(event)
  }

  return (
    <>
      {modal && (
        <DialogPortal>
          <DialogOverlay
            ref={setOverlayEl}
            data-state={open ? "open" : "closed"}
            className={minimized ? "hidden" : undefined}
            lockScroll={shown}
            scrollShards={contentEl ? [contentEl] : undefined}
          />
        </DialogPortal>
      )}
      <DialogPortal>
        <DialogPrimitive.Content
          ref={contentRef}
          className={cn(
            "fixed left-[50%] top-[50%] z-50 grid w-full max-w-lg translate-x-[-50%] translate-y-[-50%] gap-4 border bg-background p-6 shadow-lg duration-200 data-[state=open]:animate-in data-[state=closed]:animate-out data-[state=closed]:fade-out-0 data-[state=open]:fade-in-0 data-[state=closed]:zoom-out-95 data-[state=open]:zoom-in-95 data-[state=closed]:slide-out-to-left-1/2 data-[state=closed]:slide-out-to-top-[48%] data-[state=open]:slide-in-from-left-1/2 data-[state=open]:slide-in-from-top-[48%] rounded-lg",
            className,
            // Kept laid out, so a terminal or a console keeps its size.
            minimized && "invisible pointer-events-none",
          )}
          aria-describedby={props["aria-describedby"] || undefined}
          aria-hidden={minimized || undefined}
          data-minimized={minimized || undefined}
          onPointerDownOutside={handlePointerDownOutside}
          onFocusOutside={handleFocusOutside}
          onEscapeKeyDown={handleEscapeKeyDown}
          {...props}
        >
          <CanMinimizeContext.Provider value={canMinimize}>
            {children}
            {!hideClose && (
              <div className="absolute right-4 top-4 flex items-center gap-2">
                {canMinimize && <DialogMinimize className="rounded-sm opacity-70 ring-offset-background transition-opacity hover:opacity-100 focus:outline-none focus:ring-2 focus:ring-ring focus:ring-offset-2" />}
                <DialogPrimitive.Close className="rounded-sm opacity-70 ring-offset-background transition-opacity hover:opacity-100 focus:outline-none focus:ring-2 focus:ring-ring focus:ring-offset-2 disabled:pointer-events-none data-[state=open]:bg-accent data-[state=open]:text-muted-foreground">
                  <X className="h-4 w-4" />
                  <span className="sr-only">{t("actions.close")}</span>
                </DialogPrimitive.Close>
              </div>
            )}
          </CanMinimizeContext.Provider>
        </DialogPrimitive.Content>
      </DialogPortal>
    </>
  )
})
DialogContent.displayName = DialogPrimitive.Content.displayName

/**
 * Sends the dialog to the taskbar. DialogContent shows one beside its close
 * button; a dialog with a header of its own (hideClose) places it there.
 */
const DialogMinimize = React.forwardRef<HTMLButtonElement, React.ButtonHTMLAttributes<HTMLButtonElement>>(
  ({ className, children, onClick, ...props }, ref) => {
    const t = useT()
    const win = React.useContext(DialogWindowContext)
    const canMinimize = React.useContext(CanMinimizeContext)
    if (!win || !canMinimize) return null
    return (
      <button
        ref={ref}
        type="button"
        title={t("actions.minimize")}
        className={className}
        onClick={(event) => {
          onClick?.(event)
          if (!event.defaultPrevented) win.setMinimized(true)
        }}
        {...props}
      >
        {children ?? <Minus className="h-4 w-4" />}
        <span className="sr-only">{t("actions.minimize")}</span>
      </button>
    )
  },
)
DialogMinimize.displayName = "DialogMinimize"

const DialogHeader = ({ className, ...props }: React.HTMLAttributes<HTMLDivElement>) => (
  <div className={cn("flex flex-col space-y-1.5 text-center sm:text-left", className)} {...props} />
)
DialogHeader.displayName = "DialogHeader"

const DialogFooter = ({ className, ...props }: React.HTMLAttributes<HTMLDivElement>) => (
  <div className={cn("flex flex-col-reverse sm:flex-row sm:justify-end sm:space-x-2", className)} {...props} />
)
DialogFooter.displayName = "DialogFooter"

const DialogTitle = React.forwardRef<
  React.ElementRef<typeof DialogPrimitive.Title>,
  React.ComponentPropsWithoutRef<typeof DialogPrimitive.Title>
>(({ className, ...props }, ref) => {
  const win = React.useContext(DialogWindowContext)
  const node = React.useRef<HTMLHeadingElement | null>(null)
  const token = React.useRef({})
  const titleRef = React.useMemo(() => mergeRefs(ref, node), [ref])
  const owner = win?.titleOwner

  // The first title of a dialog names it on the taskbar.
  React.useLayoutEffect(() => {
    if (!win || (win.titleOwner.current && win.titleOwner.current !== token.current)) return
    win.titleOwner.current = token.current
    const text = node.current?.textContent?.replace(/\s+/g, " ").trim() ?? ""
    if (text !== win.title) win.setTitle(text)
  })
  React.useEffect(() => {
    const mine = token.current
    return () => {
      if (owner && owner.current === mine) owner.current = null
    }
  }, [owner])

  return (
    <DialogPrimitive.Title
      ref={titleRef}
      className={cn("text-lg font-semibold leading-none tracking-tight", className)}
      {...props}
    />
  )
})
DialogTitle.displayName = DialogPrimitive.Title.displayName

const DialogDescription = React.forwardRef<
  React.ElementRef<typeof DialogPrimitive.Description>,
  React.ComponentPropsWithoutRef<typeof DialogPrimitive.Description>
>(({ className, ...props }, ref) => (
  <DialogPrimitive.Description ref={ref} className={cn("text-sm text-muted-foreground", className)} {...props} />
))
DialogDescription.displayName = DialogPrimitive.Description.displayName

export {
  Dialog,
  DialogPortal,
  DialogOverlay,
  DialogClose,
  DialogTrigger,
  DialogContent,
  DialogMinimize,
  DialogHeader,
  DialogFooter,
  DialogTitle,
  DialogDescription,
}
