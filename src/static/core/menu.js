/*
 * Disclosure menus: a button (aria-expanded, aria-haspopup="menu") that
 * opens a role=menu list. Arrow keys move, Home/End jump, Escape closes and
 * returns the focus to the button, Tab or a click outside closes it.
 */
import { h, icon } from './dom.js'

let counter = 0
const openMenus = new Set()

function closeAllExcept (keep) {
  for (const menu of [...openMenus]) {
    if (menu !== keep) menu.close(false)
  }
}

document.addEventListener('pointerdown', (event) => {
  for (const menu of [...openMenus]) {
    if (!menu.contains(event.target)) menu.close(false)
  }
})

/**
 * Wire an existing button + panel (static markup). With role=menu panels
 * the focus moves through the [role^=menuitem] items; other panels (a
 * popover with links and buttons) only get open/close, Escape and click
 * outside. opts: onOpen() after opening, place() right after the panel is
 * shown (before the focus moves into it), onClose(). Returns { open(),
 * close(focusButton), isOpen() }.
 */
export function bindMenu (button, panel, opts) {
  const o = opts || {}
  const isMenu = panel.getAttribute('role') === 'menu'
  const items = () => [...panel.querySelectorAll(isMenu ? '[role^="menuitem"]' : 'a[href], button, input, select')]
    .filter((item) => !item.disabled && !item.hidden)
  const control = {
    contains: (target) => button.contains(target) || panel.contains(target),
    isOpen: () => !panel.hidden,
    open (focus = 'first') {
      closeAllExcept(control)
      panel.hidden = false
      button.setAttribute('aria-expanded', 'true')
      openMenus.add(control)
      if (o.place) o.place()
      const list = items()
      if (focus === 'last' && list.length) list[list.length - 1].focus()
      else if (focus && list.length) {
        const checked = list.find((item) => item.getAttribute('aria-checked') === 'true')
        ;(isMenu && checked ? checked : list[0]).focus()
      }
      if (o.onOpen) o.onOpen()
    },
    close (focusButton = true) {
      if (panel.hidden) return
      panel.hidden = true
      button.setAttribute('aria-expanded', 'false')
      openMenus.delete(control)
      if (o.onClose) o.onClose()
      if (focusButton) button.focus()
    }
  }
  button.setAttribute('aria-expanded', 'false')
  button.addEventListener('click', () => {
    if (control.isOpen()) control.close(false)
    else control.open()
  })
  button.addEventListener('keydown', (event) => {
    if (event.key === 'ArrowDown' && isMenu) {
      event.preventDefault()
      control.open('first')
    } else if (event.key === 'ArrowUp' && isMenu) {
      event.preventDefault()
      control.open('last')
    }
  })
  panel.addEventListener('keydown', (event) => {
    const list = items()
    const index = list.indexOf(document.activeElement)
    if (event.key === 'Escape') {
      event.preventDefault()
      event.stopPropagation()
      control.close(true)
    } else if (event.key === 'Tab') {
      control.close(false)
    } else if (isMenu && list.length && (event.key === 'ArrowDown' || event.key === 'ArrowUp')) {
      event.preventDefault()
      const step = event.key === 'ArrowDown' ? 1 : -1
      list[(index + step + list.length) % list.length].focus()
    } else if (isMenu && list.length && event.key === 'Home') {
      event.preventDefault()
      list[0].focus()
    } else if (isMenu && list.length && event.key === 'End') {
      event.preventDefault()
      list[list.length - 1].focus()
    }
  })
  panel.addEventListener('click', (event) => {
    const item = event.target instanceof Element ? event.target.closest(isMenu ? '[role^="menuitem"]' : 'a[href], [data-menu-close]') : null
    if (item && panel.contains(item)) control.close(true)
  })
  return control
}

/**
 * Keep an open list next to its button with position: fixed, so that a
 * scrolling ancestor (a .table-responsive) does not clip it: below the
 * button, or above it when there is no room below, inside the viewport. A
 * transformed ancestor (the containing block of a fixed box) is corrected
 * by measuring where the list ended up.
 */
function floating (button, panel, align) {
  const GAP = 4
  const place = () => {
    if (panel.hidden || !button.isConnected) return
    const rect = button.getBoundingClientRect()
    const width = panel.offsetWidth
    const height = panel.offsetHeight
    const viewWidth = document.documentElement.clientWidth
    const viewHeight = document.documentElement.clientHeight
    const below = rect.bottom + GAP
    const top = below + height > viewHeight && rect.top - height - GAP > 0 ? rect.top - height - GAP : below
    const wanted = align === 'start' ? rect.left : rect.right - width
    const left = Math.max(GAP, Math.min(wanted, viewWidth - width - GAP))
    panel.style.top = top + 'px'
    panel.style.left = left + 'px'
    const actual = panel.getBoundingClientRect()
    if (Math.abs(actual.top - top) > 0.5) panel.style.top = (2 * top - actual.top) + 'px'
    if (Math.abs(actual.left - left) > 0.5) panel.style.left = (2 * left - actual.left) + 'px'
  }
  return {
    place () {
      place()
      window.addEventListener('scroll', place, { capture: true, passive: true })
      window.addEventListener('resize', place)
    },
    onClose () {
      window.removeEventListener('scroll', place, { capture: true })
      window.removeEventListener('resize', place)
    }
  }
}

/**
 * A menu button. items: { label, icon?, onSelect, danger? }. Returns the
 * wrapper element (div.smr-menu). The open list floats (position: fixed),
 * so it is not clipped inside a scrolling table.
 */
export function menuButton (o) {
  counter += 1
  const id = 'smr-menu-' + counter
  const button = h('button', {
    type: 'button',
    class: ['btn', 'btn-sm', o.buttonClass || 'btn-outline-secondary'],
    aria: { haspopup: 'menu', expanded: 'false', controls: id, label: o.ariaLabel || null }
  }, o.icon ? icon(o.icon) : null, o.label ? h('span', { class: o.icon ? 'ms-1' : null, text: o.label }) : null,
  icon('chevron-down', { class: 'ms-1 small' }))
  const list = h('ul', {
    id,
    class: ['smr-menu-list', 'smr-menu-floating', o.align === 'start' ? 'smr-menu-start' : 'smr-menu-end'],
    role: 'menu',
    hidden: true,
    aria: { label: o.ariaLabel || o.label || null }
  })
  let control = null
  for (const item of o.items || []) {
    const entry = h('button', {
      type: 'button',
      role: 'menuitem',
      class: item.danger ? 'smr-menu-danger' : null,
      on: {
        click: () => {
          control.close(true) // before onSelect: a dialog it opens returns the focus to the button
          item.onSelect()
        }
      }
    }, item.icon ? icon(item.icon) : null, ' ', item.label)
    list.append(h('li', { role: 'none' }, entry))
  }
  const wrapper = h('div', { class: 'smr-menu' }, button, list)
  control = bindMenu(button, list, floating(button, list, o.align === 'start' ? 'start' : 'end'))
  return wrapper
}
