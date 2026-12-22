/** A touch screen (a phone or tablet): less memory to spend, and often phone data. */
export const TOUCH = typeof window !== "undefined" && window.matchMedia("(pointer: coarse)").matches;
