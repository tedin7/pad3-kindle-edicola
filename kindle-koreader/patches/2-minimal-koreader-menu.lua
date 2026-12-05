-- Minimalist KOReader cleanup: disables 28 unused plugins (once, respecting future user toggles)
-- and declutters FileManager & Reader top menus while keeping every essential feature intact.
-- Rollback: delete this file (and re-enable any plugin via Tools -> More tools -> Plugin management).

local DISABLED_MARKER = "minimal_koreader_plugins_v1"
if not G_reader_settings:isTrue(DISABLED_MARKER) then
    local disabled = G_reader_settings:readSetting("plugins_disabled") or {}
    local clutter_plugins = {
        "archiveviewer",
        "autoturn",
        "batterystat",
        "bookshortcuts",
        "calibre",
        "cloudstorage",
        "coverimage",
        "docsettingtweak",
        "exporter",
        "externalkeyboard",
        "hello",
        "hotkeys",
        "httpinspector",
        "japanese",
        "keepalive",
        "kosync",
        "movetoarchive",
        "newsdownloader",
        "perceptionexpander",
        "profiles",
        "qrclipboard",
        "readtimer",
        "systemstat",
        "terminal",
        "texteditor",
        "timesync",
        "vocabbuilder",
        "wallabag",
    }
    -- NEVER disable: SSH, minifluxsync, coverbrowser, gestures, autosuspend, autostandby, autodim, autowarmth, statistics, opds
    for _, name in ipairs(clutter_plugins) do
        disabled[name] = true
    end
    G_reader_settings:saveSetting("plugins_disabled", disabled)
    G_reader_settings:saveSetting(DISABLED_MARKER, true)
    G_reader_settings:flush()
end

-- Declutter top menu orders cleanly (keeps Wi-Fi/SSH, light, gestures, fonts, dictionary, search, bookmarks, stats, exit)
local function pruneList(tbl, remove_set)
    if type(tbl) ~= "table" then return end
    local out = {}
    local prev_sep = true
    for _, item in ipairs(tbl) do
        local is_sep = (type(item) == "string" and item:match("^%-%-%-%-"))
        if is_sep then
            if not prev_sep then
                table.insert(out, item)
                prev_sep = true
            end
        elseif not remove_set[item] then
            table.insert(out, item)
            prev_sep = false
        end
    end
    while #out > 0 and type(out[#out]) == "string" and out[#out]:match("^%-%-%-%-") do
        table.remove(out)
    end
    for i = #tbl, 1, -1 do tbl[i] = nil end
    for i, v in ipairs(out) do tbl[i] = v end
end

local function cleanMenuOrder(order)
    if type(order) ~= "table" then return end

    -- Put "Edicola & Home" right at the top of Tools
    if type(order.tools) == "table" then
        table.insert(order.tools, 1, "minifluxsync")
        pruneList(order.tools, {
            read_timer = true, calibre = true, exporter = true,
            progress_sync = true, cloud_storage = true, cloudstorage = true,
            move_to_archive = true, wallabag = true, news_downloader = true,
            text_editor = true, profiles = true, qrclipboard = true,
        })
    end

    pruneList(order.more_tools, {
        auto_frontlight = true, battery_statistics = true, book_shortcuts = true,
        synchronize_time = true, keep_alive = true, doc_setting_tweak = true,
        terminal = true, developer_options = true,
    })

    pruneList(order.search, {
        vocabbuilder = true,
        dictionary_lookup_history = true,
        wikipedia_lookup = true,
        wikipedia_history = true,
        find_book_in_calibre_catalog = true,
    })

    pruneList(order.main, {
        mass_storage_actions = true,
        ota_update = true,
    })

    pruneList(order.help, {
        quickstart_guide = true,
        report_bug = true,
        plugins_disable_external = true,
        system_statistics = true,
    })

    pruneList(order.filemanager_settings, {
        reverse_sorting = true,
        sort_mixed = true,
        start_with = true,
    })
end

local ok_fm, fm_order = pcall(require, "ui/elements/filemanager_menu_order")
if ok_fm then cleanMenuOrder(fm_order) end

local ok_rd, rd_order = pcall(require, "ui/elements/reader_menu_order")
if ok_rd then cleanMenuOrder(rd_order) end
