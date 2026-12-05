"use client"

// One choice from a list, with the dropdown used across the Monitor.
import type React from "react"
import { Select, SelectContent, SelectGroup, SelectItem, SelectLabel, SelectSeparator, SelectTrigger, SelectValue } from "./ui/select"

// The dropdown does not take an empty value, which some lists use for
// "any" or "none": it stands in for it.
const EMPTY = "__empty__"

export interface Option {
  value: string | number
  label: React.ReactNode
  disabled?: boolean
  // Options with a group are listed under its heading, after those without one.
  group?: string
}

const toItem = (value: string | number) => (value === "" ? EMPTY : String(value))

const item = (option: Option) => (
  <SelectItem key={toItem(option.value)} value={toItem(option.value)} disabled={option.disabled}>{option.label}</SelectItem>
)

export function OptionSelect({ value, onChange, options, className, ariaLabel, disabled }: {
  value: string | number | undefined
  onChange: (value: string) => void
  options: Option[]
  className?: string
  ariaLabel?: string
  disabled?: boolean
}) {
  return (
    <Select value={toItem(value ?? "")} disabled={disabled} onValueChange={v => onChange(v === EMPTY ? "" : v)}>
      <SelectTrigger aria-label={ariaLabel} className={className}>
        <SelectValue />
      </SelectTrigger>
      <SelectContent>
        {options.filter(option => !option.group).map(item)}
        {[...new Set(options.flatMap(option => option.group ? [option.group] : []))].map((group, index) => (
          <SelectGroup key={group}>
            {(index > 0 || options.some(option => !option.group)) && <SelectSeparator />}
            <SelectLabel className="text-xs font-medium text-muted-foreground">{group}</SelectLabel>
            {options.filter(option => option.group === group).map(item)}
          </SelectGroup>
        ))}
      </SelectContent>
    </Select>
  )
}
