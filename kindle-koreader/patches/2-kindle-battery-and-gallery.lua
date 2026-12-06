-- Smart Kindle battery conservation + crisp anti-ghosting gallery screensaver config.
-- Applied once (respects any future manual user changes in KOReader settings).
-- Rollback: delete this patch file.

local marker = "kindle_battery_and_gallery_v2"
if G_reader_settings:isTrue(marker) then return end

-- 1. Battery conservation:
-- Auto-suspend to deep sleep after 10 minutes idle (turns off CPU + Wi-Fi radio automatically)
G_reader_settings:saveSetting("auto_suspend_timeout_seconds", 600)
-- Gently dim frontlight to 20% after 2 minutes idle (big frontlight battery saver)
G_reader_settings:saveSetting("autodim_starttime_minutes", 2)
G_reader_settings:saveSetting("autodim_duration_seconds", 5)
G_reader_settings:saveSetting("autodim_fraction", 20)

-- Keep AutoStandby disabled while reading so Kindle Wi-Fi/SSH stays responsive for 1-tap sync
-- (Auto-Suspend at 10 min already puts CPU + Wi-Fi into deep sleep when idle).
local ok_ls, LuaSettings = pcall(require, "luasettings")
local ok_ds, DataStorage = pcall(require, "datastorage")
if ok_ls and ok_ds and LuaSettings and DataStorage then
    local as_cfg = LuaSettings:open(DataStorage:getSettingsDir() .. "/autostandby.lua")
    as_cfg:saveSetting("forbidden", true)
    as_cfg:flush()
end

-- 2. Fine-Art E-Ink Gallery Screensaver (all images together in one folder + 1x crisp anti-ghosting redraw)
G_reader_settings:saveSetting("screensaver_type", "random_image")
G_reader_settings:saveSetting("screensaver_dir", "/mnt/us/screensavers/space/fullscreen")
G_reader_settings:saveSetting("screensaver_img_background", "white")
G_reader_settings:saveSetting("screensaver_show_message", false)
G_reader_settings:saveSetting("screensaver_stretch_images", false)
G_reader_settings:saveSetting("screensaver_extra_flash_count", 1)
G_reader_settings:saveSetting("screensaver_extra_flash_delay", 500)

G_reader_settings:saveSetting(marker, true)
G_reader_settings:flush()
