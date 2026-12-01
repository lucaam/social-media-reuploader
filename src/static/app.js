/*
 * Admin console of social-media-reuploader: the entry module.
 *
 * The theme is already applied before the first paint (static/theme.js);
 * here the theme menus are wired and the console boots: GET config + api/me,
 * then the console (core/shell.js), the login screen or the not-admin screen.
 */
import { boot } from './core/auth.js'
import { initTheme } from './core/theme.js'

initTheme()
boot()
