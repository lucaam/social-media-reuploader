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
 * outside. Returns { open(), close(focusButton), isOpen() }.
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
 * A menu button. items: { label, icon?, onSelect, danger? }. Returns the
 * wrapper element (div.smr-menu).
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
    class: ['smr-menu-list', o.align === 'start' ? 'smr-menu-start' : 'smr-menu-end'],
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
  control = bindMenu(button, list)
  return wrapper
}
