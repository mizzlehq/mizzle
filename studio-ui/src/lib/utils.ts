import type { KeyboardEvent } from "react"

export { cn } from "cn"

/** Enter as a command, not the Enter that ends the input of a Japanese or Chinese word. */
export const isEnter = (e: KeyboardEvent): boolean =>
  e.key === "Enter" && !e.nativeEvent.isComposing
