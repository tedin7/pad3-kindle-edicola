-- User-space setup, applied once on a normal KOReader restart.
-- Rollback: disable/remove this patch, restore pre-change settings from backup.
local marker = "kindle_workflow_setup_20261004"
if G_reader_settings:isTrue(marker) then return end
local LuaSettings = require("luasettings")
local DataStorage = require("datastorage")
local settings_dir = DataStorage:getSettingsDir()

G_reader_settings:saveSetting("SSH_allow_no_password", false)
G_reader_settings:saveSetting("SSH_key_only_auth", true)
G_reader_settings:saveSetting("SSH_autostart", true)
G_reader_settings:saveSetting("SSH_force_kill_clients", false)
G_reader_settings:saveSetting("ignore_hold_corners", false)

local gestures = LuaSettings:open(settings_dir .. "/gestures.lua")
local reader = gestures:readSetting("gesture_reader", {})
reader.hold_top_left_corner = { exit = true }
gestures:saveSetting("gesture_reader", reader)
gestures:flush()

-- Keep current document typography intact until the visual comparison.
-- These profiles are manually selectable; no autoexec or forced default.
local profiles = LuaSettings:open(settings_dir .. "/profiles.lua")
local function profile(name, font, hint, gamma, weight, refresh)
    local p = {
        settings = { name = name, registered = true },
        set_font = font, font_hinting = hint, font_gamma = gamma,
        font_base_weight = weight, font_kerning = 3,
        set_day_refresh_rate = refresh,
    }
    profiles:saveSetting(name, p)
end
profile("PAPER baseline", "Noto Serif", 2, 15, 0, 6)
profile("CRISP baseline", "Noto Serif", 2, 20, 0.5, 3)
profile("CLEAN baseline", "Noto Serif", 2, 15, 0, 1)
for _, font in ipairs({"Noto Serif", "Bookerly", "Literata"}) do
    profile("AB " .. font .. " auto", font, 2, 15, 0, 6)
    profile("AB " .. font .. " off", font, 0, 15, 0, 6)
end
for _, interval in ipairs({1, 3, 5, 6}) do
    local name = "Refresh " .. interval
    profiles:saveSetting(name, { settings = {name=name,registered=true}, set_day_refresh_rate=interval })
end
profiles:flush()

-- Use CoverBrowser's own configuration API, touching only its user database.
local BookInfoManager = dofile("plugins/coverbrowser.koplugin/bookinfomanager.lua")
BookInfoManager:saveSetting("filemanager_display_mode", "mosaic_image")
BookInfoManager:saveSetting("history_display_mode", "mosaic_image")
BookInfoManager:saveSetting("collection_display_mode", "mosaic_image")
BookInfoManager:saveSetting("nb_cols_portrait", 3)
BookInfoManager:saveSetting("nb_rows_portrait", 3)
BookInfoManager:closeDbConnection()

G_reader_settings:saveSetting(marker, true)
G_reader_settings:flush()
