-- Visual & reading polish for RSS articles, charts, Home dir, and CoverBrowser on Kindle KT6.
-- Rollback: delete this patch file.
local marker = "kindle_rss_polish_20261205_v2"
if not G_reader_settings:isTrue(marker) then
    -- Clean full e-ink refresh automatically on pages containing charts/photos (no ghosting)
    G_reader_settings:saveSetting("refresh_on_pages_with_images", true)

    -- Default Home folder = clean Books library (RSS lives separately in /mnt/us/RSS)
    G_reader_settings:saveSetting("home_dir", "/mnt/us/Books")
    G_reader_settings:saveSetting("lastdir", "/mnt/us/Books")

    -- Sleek single-line bottom status bar with hairline progress bar
    local footer = G_reader_settings:readSetting("footer", {})
    footer.all_at_once = true
    footer.disable_progress_bar = false
    footer.progress_style_thin = true
    footer.progress_style_thin_height = 3
    footer.container_height = 24
    footer.text_font_size = 13
    footer.pages_left_book = true
    footer.percentage = true
    footer.book_time_to_read = true
    footer.battery = true
    footer.time = true
    footer.hide_empty_generators = true
    G_reader_settings:saveSetting("footer", footer)

    -- CoverBrowser mosaic polish: sleek reading progress bar on covers
    local ok, BookInfoManager = pcall(dofile, "plugins/coverbrowser.koplugin/bookinfomanager.lua")
    if ok and BookInfoManager then
        BookInfoManager:saveSetting("filemanager_display_mode", "mosaic_image")
        BookInfoManager:saveSetting("nb_cols_portrait", 3)
        BookInfoManager:saveSetting("nb_rows_portrait", 3)
        BookInfoManager:saveSetting("show_progress_in_mosaic", true)
        BookInfoManager:closeDbConnection()
    end

    G_reader_settings:saveSetting(marker, true)
    G_reader_settings:flush()
end

-- Smart Home button in FileManager: tapping the top-left Home icon always opens LA MIA EDICOLA (Libri / Edicola RSS)
-- (Long-pressing Home still opens KOReader's folder menu.)
local ok_fm, FileManager = pcall(require, "apps/filemanager/filemanager")
if ok_fm and FileManager and FileManager.onHome then
    local Event = require("ui/event")
    local UIManager = require("ui/uimanager")
    local orig_onHome = FileManager.onHome
    FileManager.onHome = function(self)
        if self.minifluxsync and self.minifluxsync.showHomeLauncher then
            self.minifluxsync:showHomeLauncher()
            return true
        end
        if UIManager:broadcastEvent(Event:new("EdicolaOpenHome")) then
            return true
        end
        return orig_onHome(self)
    end
end

-- One-time thumb gestures for fast RSS triage while reading (customizable anytime in Gestures):
--   Hold bottom-right corner -> Mark read & jump straight to next article
--   Hold bottom-left corner  -> Quick RSS menu (Mark read & back, Star, Edicola, Home)
local ges_marker = "edicola_rss_gestures_v1"
if not G_reader_settings:isTrue(ges_marker) then
    G_reader_settings:saveSetting("ignore_hold_corners", false)
    local ok_ls, LuaSettings = pcall(require, "luasettings")
    local ok_ds, DataStorage = pcall(require, "datastorage")
    if ok_ls and ok_ds and LuaSettings and DataStorage then
        local g = LuaSettings:open(DataStorage:getSettingsDir() .. "/gestures.lua")
        local reader = g:readSetting("gesture_reader", {})
        if not reader.hold_bottom_right_corner or next(reader.hold_bottom_right_corner) == nil then
            reader.hold_bottom_right_corner = { miniflux_mark_read_next = true }
        end
        if not reader.hold_bottom_left_corner or next(reader.hold_bottom_left_corner) == nil then
            reader.hold_bottom_left_corner = { miniflux_quick_menu = true }
        end
        g:saveSetting("gesture_reader", reader)
        g:flush()
    end
    G_reader_settings:saveSetting(ges_marker, true)
    G_reader_settings:flush()
end
