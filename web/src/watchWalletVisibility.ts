// A wallet response belongs to the visibility period in which it was requested.
// Main workbench polling can continue while hidden for purposes such as revocation.
export function createWalletVisibility() {
  let generation = 0
  let open = false
  return {
    hide() {
      open = false
      ++generation
    },
    show() { open = true },
    begin() { return open ? generation : undefined },
    accepts(ticket: number | undefined) {
      return open && ticket !== undefined && ticket === generation
    },
  }
}
