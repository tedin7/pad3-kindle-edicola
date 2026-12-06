--[[--
Miniflux RSS Sync, Home Launcher (Libri / Edicola RSS), Native RSS App,
Bidirectional Star, Daily Digest & AI Reading Assistant for Kindle KOReader.
--]]--

local ButtonDialog = require("ui/widget/buttondialog")
local DataStorage = require("datastorage")
local Dispatcher = require("dispatcher")
local InfoMessage = require("ui/widget/infomessage")
local InputDialog = require("ui/widget/inputdialog")
local JSON = require("json")
local NetworkMgr = require("ui/network/manager")
local TextViewer = require("ui/widget/textviewer")
local UIManager = require("ui/uimanager")
local WidgetContainer = require("ui/widget/container/widgetcontainer")
local http = require("socket.http")
local ltn12 = require("ltn12")
local util = require("util")
local _ = require("gettext")

local Catalog = require("edicola_catalog")
local EdicolaUI = require("edicola_ui")

local URL_FILE = DataStorage:getSettingsDir() .. "/kindle-companion-url.txt"
local TOKEN_FILE = DataStorage:getSettingsDir() .. "/kindle-companion-token.txt"

-- Session-wide state shared across ReaderUI <-> FileManager transitions
local session_state = {
    boot_home_shown = false,
    return_app = nil, -- "rss" | "books" | nil
}

local MinifluxSync = WidgetContainer:extend{
    name = "minifluxsync",
    is_doc_only = false,
}

local function readTrimmed(path)
    local f = io.open(path, "r")
    if not f then return nil end
    local s = f:read("*a")
    f:close()
    if not s then return nil end
    return (s:gsub("^%s+", ""):gsub("%s+$", ""))
end

function MinifluxSync:isHomeOnBootEnabled()
    return G_reader_settings:readSetting("edicola_home_on_boot", true)
end

function MinifluxSync:init()
    self:registerActions()
    self.ui.menu:registerToMainMenu(self)
    if self.document and self.ui and self.ui.highlight then
        self:addAIHighlightButtons()
        -- Remember whether we are reading an RSS article so closing it returns to Edicola RSS
        local fp = self.document.file or ""
        if fp:find("/RSS/", 1, true) then
            session_state.return_app = "rss"
        else
            session_state.return_app = "books"
        end
    elseif not self.document then
        -- FileManager init: either open Home Launcher on startup or return to Edicola RSS App
        if session_state.return_app == "rss" then
            session_state.return_app = nil
            UIManager:nextTick(function()
                self:openRssApp()
            end)
        elseif not session_state.boot_home_shown and self:isHomeOnBootEnabled() then
            session_state.boot_home_shown = true
            UIManager:nextTick(function()
                self:showHomeLauncher()
            end)
        end
    end
end

function MinifluxSync:registerActions()
    Dispatcher:registerAction("edicola_open_home", {
        category = "none",
        event = "EdicolaOpenHome",
        title = _("Home: App Switcher (Libri / Edicola)"),
        general = true,
    })
    Dispatcher:registerAction("edicola_open_rss", {
        category = "none",
        event = "EdicolaOpenRSS",
        title = _("App: Edicola RSS"),
        general = true,
    })
    Dispatcher:registerAction("edicola_open_books", {
        category = "none",
        event = "EdicolaOpenBooks",
        title = _("App: I miei Libri"),
        general = true,
    })
    Dispatcher:registerAction("miniflux_sync_now", {
        category = "none",
        event = "MinifluxSyncNow",
        title = _("RSS: Sincronizza ora"),
        general = true,
    })
    Dispatcher:registerAction("miniflux_toggle_star", {
        category = "none",
        event = "MinifluxToggleStar",
        title = _("RSS: Stella su Miniflux"),
        reader = true,
    })
    Dispatcher:registerAction("miniflux_mark_read_next", {
        category = "none",
        event = "MinifluxMarkReadNext",
        title = _("RSS: Segna letto & Apri prossimo"),
        reader = true,
    })
    Dispatcher:registerAction("miniflux_mark_read_back", {
        category = "none",
        event = "MinifluxMarkReadBack",
        title = _("RSS: Segna letto & Torna a Edicola"),
        reader = true,
    })
    Dispatcher:registerAction("miniflux_quick_menu", {
        category = "none",
        event = "MinifluxQuickMenu",
        title = _("RSS: Menu rapido"),
        reader = true,
    })
    Dispatcher:registerAction("miniflux_daily_digest", {
        category = "none",
        event = "MinifluxDailyDigest",
        title = _("RSS: Genera Edizione Quotidiana"),
        general = true,
    })
end

function MinifluxSync:onEdicolaOpenHome()
    self:showHomeLauncher()
    return true
end

function MinifluxSync:onEdicolaOpenRSS()
    self:openRssApp()
    return true
end

function MinifluxSync:onEdicolaOpenBooks()
    self:openBooksApp()
    return true
end

function MinifluxSync:onMinifluxSyncNow()
    self:triggerSync()
    return true
end

function MinifluxSync:onMinifluxToggleStar()
    self:toggleCurrentStar()
    return true
end

function MinifluxSync:onMinifluxMarkReadNext()
    self:markCurrentReadAndGo(true)
    return true
end

function MinifluxSync:onMinifluxMarkReadBack()
    self:markCurrentReadAndGo(false)
    return true
end

function MinifluxSync:onMinifluxQuickMenu()
    self:showQuickRssMenu()
    return true
end

function MinifluxSync:onMinifluxDailyDigest()
    self:triggerDaily()
    return true
end

function MinifluxSync:showHomeLauncher()
    EdicolaUI.showHome(self)
end

function MinifluxSync:openRssApp()
    EdicolaUI.showRssApp(self, "all")
end

function MinifluxSync:openBooksApp(raw_folders)
    session_state.return_app = "books"
    local target = raw_folders and "/mnt/us" or Catalog.BOOKS_DIR
    local ok, FM = pcall(require, "apps/filemanager/filemanager")
    if not (ok and FM) then return end
    if self.document and self.ui and self.ui.onClose then
        -- Follow ReaderUI's exact teardown sequence so UIManager always keeps a root widget
        self.ui:onClose()
        FM:showFiles(target)
        return
    end
    if FM.instance and FM.instance.file_chooser then
        FM.instance.file_chooser:changeToPath(target)
    else
        FM:showFiles(target)
    end
end

function MinifluxSync:openDocument(filepath, area)
    if not filepath then return end
    session_state.return_app = area or (filepath:find("/RSS/", 1, true) and "rss" or "books")
    local ok, ReaderUI = pcall(require, "apps/reader/readerui")
    if ok and ReaderUI then
        ReaderUI:showReader(filepath)
    else
        UIManager:show(InfoMessage:new{ text = "Impossibile aprire il file:\n" .. tostring(filepath), timeout = 4 })
    end
end

function MinifluxSync:apiPost(endpoint, payload, timeout_sec)
    local base = readTrimmed(URL_FILE)
    if not base or base == "" then
        return nil, "URL companion non trovato.\nVerifica che il Wi-Fi e il relay sul tablet siano attivi."
    end
    local token = readTrimmed(TOKEN_FILE) or ""
    local body_str = JSON.encode(payload or {})
    local chunks = {}
    local prev_timeout = http.TIMEOUT
    http.TIMEOUT = timeout_sec or 90
    local ok_req, code = http.request{
        url = base .. endpoint,
        method = "POST",
        headers = {
            ["Content-Type"] = "application/json",
            ["Content-Length"] = tostring(#body_str),
            ["X-Kindle-Token"] = token,
        },
        source = ltn12.source.string(body_str),
        sink = ltn12.sink.table(chunks),
    }
    http.TIMEOUT = prev_timeout
    if not ok_req then
        return nil, "Server Proxmox non raggiungibile (" .. tostring(code) .. ").\nVerifica Wi-Fi e relay del tablet."
    end
    local raw = table.concat(chunks)
    local ok_json, decoded = pcall(JSON.decode, raw)
    if not ok_json or type(decoded) ~= "table" then
        return nil, "Risposta non valida (HTTP " .. tostring(code) .. "): " .. raw:sub(1, 160)
    end
    if tonumber(code) ~= 200 then
        return nil, decoded.error or ("Errore HTTP " .. tostring(code))
    end
    return decoded, nil
end

function MinifluxSync:refreshFileManager()
    local ok, FileManager = pcall(require, "apps/filemanager/filemanager")
    if ok and FileManager and FileManager.instance and FileManager.instance.file_chooser then
        FileManager.instance.file_chooser:refreshPath()
    end
end

function MinifluxSync:currentEntryId()
    local fp = self.ui and self.ui.document and self.ui.document.file
    if not fp then return nil end
    local id_str = fp:match("%[mf(%d+)%]")
    return id_str and tonumber(id_str) or nil
end

function MinifluxSync:currentDocTitle()
    if self.ui and self.ui.doc_props and self.ui.doc_props.title then
        return self.ui.doc_props.title
    end
    local fp = self.ui and self.ui.document and self.ui.document.file
    return fp and fp:match("([^/]+)$") or ""
end

function MinifluxSync:triggerSync(on_done)
    NetworkMgr:runWhenOnline(function()
        local wait_msg = InfoMessage:new{ text = _("Sincronizzazione RSS in corso…") }
        UIManager:show(wait_msg)
        UIManager:forceRePaint()
        UIManager:scheduleIn(0.1, function()
            local res, err = self:apiPost("/sync", {}, 120)
            UIManager:close(wait_msg)
            if err then
                UIManager:show(InfoMessage:new{ text = "Sync fallita:\n" .. err, timeout = 5 })
                return
            end
            if res.skipped then
                UIManager:show(InfoMessage:new{ text = "Sincronizzazione già in corso su Proxmox.", timeout = 3 })
                return
            end
            self:refreshFileManager()
            Catalog.invalidate()
            local msg = string.format(
                "Sync completata!\n• Nuovi caricati: %d\n• Segnati letti: %d\n• Rimossi dal Kindle: %d\n• Evidenziazioni salvate: %d",
                tonumber(res.uploaded) or 0,
                tonumber(res.marked_read) or 0,
                tonumber(res.removed) or 0,
                tonumber(res.archived_highlights) or 0
            )
            UIManager:show(InfoMessage:new{ text = msg, timeout = 3 })
            if on_done then on_done(res) end
        end)
    end)
end

function MinifluxSync:triggerDaily(on_done)
    NetworkMgr:runWhenOnline(function()
        local wait_msg = InfoMessage:new{ text = _("Generazione Edizione Quotidiana in corso…") }
        UIManager:show(wait_msg)
        UIManager:forceRePaint()
        UIManager:scheduleIn(0.1, function()
            local res, err = self:apiPost("/daily", { max_items = 24 }, 150)
            UIManager:close(wait_msg)
            if err then
                UIManager:show(InfoMessage:new{ text = "Errore Edizione Quotidiana:\n" .. err, timeout = 5 })
                return
            end
            self:refreshFileManager()
            Catalog.invalidate()
            local msg = string.format(
                "Rassegna %s pronta!\n• %d articoli · %d immagini/grafici\n• ~%d min di lettura",
                tostring(res.date or ""),
                tonumber(res.articles) or 0,
                tonumber(res.images) or 0,
                tonumber(res.total_mins) or 0
            )
            UIManager:show(InfoMessage:new{ text = msg, timeout = 4 })
            if on_done then on_done(res) end
        end)
    end)
end

function MinifluxSync:currentChapterTitle()
    if self.ui and self.ui.toc and self.ui.getCurrentPage then
        local ok, chap = pcall(function()
            return self.ui.toc:getTocTitleByPage(self.ui:getCurrentPage())
        end)
        if ok and chap and chap ~= "" then
            return chap
        end
    end
    return nil
end

function MinifluxSync:toggleStarById(eid, on_done)
    local wait_msg = InfoMessage:new{ text = _("Aggiornamento stellina su Miniflux…") }
    UIManager:show(wait_msg)
    UIManager:forceRePaint()
    UIManager:scheduleIn(0.1, function()
        local res, err = self:apiPost("/star", { entry_id = eid }, 20)
        UIManager:close(wait_msg)
        if err then
            UIManager:show(InfoMessage:new{ text = "Errore stellina:\n" .. err, timeout = 4 })
            return
        end
        local txt = res.starred
            and "★ Salvato nei preferiti (Miniflux & Capy)!"
            or "☆ Stellina rimossa su Miniflux & Capy."
        UIManager:show(InfoMessage:new{ text = txt, timeout = 2 })
        Catalog.updateStarInCache(eid, res.starred)
        if on_done then on_done(res.starred) end
    end)
end

function MinifluxSync:markReadById(eid, local_path, on_done)
    local wait_msg = InfoMessage:new{ text = _("Segno come letto su Miniflux…") }
    UIManager:show(wait_msg)
    UIManager:forceRePaint()
    UIManager:scheduleIn(0.1, function()
        local res, err = self:apiPost("/mark-read", { entry_id = eid }, 20)
        UIManager:close(wait_msg)
        if err then
            UIManager:show(InfoMessage:new{ text = "Errore:\n" .. err, timeout = 4 })
            return
        end
        if local_path then
            pcall(os.remove, local_path)
        end
        Catalog.removeFromCache(eid, local_path)
        UIManager:show(InfoMessage:new{ text = "✓ Segnato letto su Miniflux & archiviato.", timeout = 2 })
        if on_done then on_done(res) end
    end)
end

function MinifluxSync:markCurrentReadAndGo(open_next)
    local fp = self.ui and self.ui.document and self.ui.document.file
    local eid = self:currentEntryId()
    local is_rss_single = fp and fp:find("/RSS/", 1, true) and not fp:find("/_Edizione Quotidiana/", 1, true)
    if not (eid or is_rss_single) then
        UIManager:show(InfoMessage:new{
            text = _("Azione attiva solo sugli articoli RSS."),
            timeout = 1.5,
        })
        return
    end

    local next_art = open_next and Catalog.findNextArticle(fp, eid) or nil
    local wait_msg = InfoMessage:new{ text = _("✓ Segno letto…") }
    UIManager:show(wait_msg)
    UIManager:forceRePaint()

    UIManager:scheduleIn(0.05, function()
        -- Notify Proxmox (short timeout; even if offline, local delete marks it read on next sync!)
        if eid then
            self:apiPost("/mark-read", { entry_id = eid }, 6)
        end
        if fp then
            pcall(os.remove, fp)
            local sdr = fp:gsub("%.epub$", ".sdr")
            if sdr ~= fp then
                pcall(os.execute, "rm -rf '" .. sdr:gsub("'", "'\\''") .. "'")
            end
        end
        Catalog.removeFromCache(eid, fp)
        UIManager:close(wait_msg)

        if open_next and next_art and next_art.path then
            self:openDocument(next_art.path, "rss")
            UIManager:show(InfoMessage:new{
                text = "✓ Segnato letto → Prossimo:\n" .. tostring(next_art.title or ""),
                timeout = 1.8,
            })
        else
            session_state.return_app = "rss"
            local ok_fm, FM = pcall(require, "apps/filemanager/filemanager")
            if self.ui and self.ui.onClose then
                self.ui:onClose()
            end
            if ok_fm and FM then
                FM:showFiles(Catalog.BOOKS_DIR)
            end
        end
    end)
end

function MinifluxSync:showQuickRssMenu()
    local fp = self.ui and self.ui.document and self.ui.document.file or ""
    local eid = self:currentEntryId()
    local is_rss_single = fp:find("/RSS/", 1, true) ~= nil and fp:find("/_Edizione Quotidiana/", 1, true) == nil
    local can_star = (eid ~= nil) or (self:currentChapterTitle() ~= nil)
    local dlg
    local btns = {}

    if eid or is_rss_single then
        table.insert(btns, {
            {
                text = _("✓ Segna letto & Apri prossimo"),
                callback = function()
                    UIManager:close(dlg)
                    self:markCurrentReadAndGo(true)
                end,
            },
        })
        table.insert(btns, {
            {
                text = _("✓ Segna letto & Torna a Edicola"),
                callback = function()
                    UIManager:close(dlg)
                    self:markCurrentReadAndGo(false)
                end,
            },
        })
    end

    if can_star then
        table.insert(btns, {
            {
                text = _("★ Stella / Rimuovi stellina (Miniflux)"),
                callback = function()
                    UIManager:close(dlg)
                    self:toggleCurrentStar()
                end,
            },
        })
    end

    table.insert(btns, {
        {
            text = _("Edicola RSS"),
            callback = function()
                UIManager:close(dlg)
                self:openRssApp()
            end,
        },
        {
            text = _("Home"),
            callback = function()
                UIManager:close(dlg)
                self:showHomeLauncher()
            end,
        },
    })

    dlg = ButtonDialog:new{
        title = _("Azioni rapide Edicola"),
        buttons = btns,
    }
    UIManager:show(dlg)
end

function MinifluxSync:toggleCurrentStar()
    local eid = self:currentEntryId()
    local chap = self:currentChapterTitle()
    if not eid and not chap then
        UIManager:show(InfoMessage:new{
            text = "Apri un articolo RSS (singolo o nella Rassegna Quotidiana) per mettergli la stellina.",
            timeout = 3,
        })
        return
    end
    local wait_msg = InfoMessage:new{ text = _("Aggiornamento stellina su Miniflux…") }
    UIManager:show(wait_msg)
    UIManager:forceRePaint()
    UIManager:scheduleIn(0.1, function()
        local payload = eid and { entry_id = eid } or { chapter_title = chap }
        local res, err = self:apiPost("/star", payload, 20)
        UIManager:close(wait_msg)
        if err then
            UIManager:show(InfoMessage:new{ text = "Errore stellina:\n" .. err, timeout = 4 })
            return
        end
        local title_s = (res.title and res.title ~= "") and ("\n" .. res.title) or ""
        local txt = res.starred
            and ("★ Salvato nei preferiti (Miniflux & Capy)!" .. title_s)
            or ("☆ Stellina rimossa su Miniflux & Capy." .. title_s)
        UIManager:show(InfoMessage:new{ text = txt, timeout = 3 })
    end)
end

function MinifluxSync:runAI(mode, selected_text, question)
    local wait_msg = InfoMessage:new{
        text = mode == "translate" and _("Traduzione AI in corso…") or _("AI Assistant sta rispondendo…")
    }
    UIManager:show(wait_msg)
    UIManager:forceRePaint()
    UIManager:scheduleIn(0.1, function()
        local res, err = self:apiPost("/ai/ask", {
            mode = mode,
            text = selected_text,
            question = question or "",
            title = self:currentDocTitle(),
        }, 35)
        UIManager:close(wait_msg)
        if err then
            UIManager:show(InfoMessage:new{ text = "AI Assistant:\n" .. err, timeout = 5 })
            return
        end
        local title = mode == "translate" and "AI · Traduzione" or (mode == "ask" and "AI · Risposta" or "AI · Spiegazione")
        UIManager:show(TextViewer:new{
            title = title,
            text = tostring(res.answer or "(nessuna risposta)"),
            justified = false,
        })
    end)
end

function MinifluxSync:addAIHighlightButtons()
    local function getSelected(this)
        if not (this.selected_text and this.selected_text.text) then return "" end
        return util.cleanupSelectedText(this.selected_text.text)
    end

    self.ui.highlight:addToHighlightDialog("11_1_ai_explain", function(this)
        return {
            text = _("AI: Spiega"),
            callback = function()
                local txt = getSelected(this)
                this:onClose()
                if txt ~= "" then self:runAI("explain", txt) end
            end,
        }
    end)

    self.ui.highlight:addToHighlightDialog("11_2_ai_translate", function(this)
        return {
            text = _("AI: Traduci"),
            callback = function()
                local txt = getSelected(this)
                this:onClose()
                if txt ~= "" then self:runAI("translate", txt) end
            end,
        }
    end)

    self.ui.highlight:addToHighlightDialog("11_3_ai_ask", function(this)
        return {
            text = _("AI: Chiedi…"),
            callback = function()
                local txt = getSelected(this)
                this:onClose()
                if txt == "" then return end
                local dlg
                dlg = InputDialog:new{
                    title = _("Chiedi all'AI sul passaggio"),
                    input = "",
                    input_hint = _("Es: fammi un esempio semplice / contesto storico…"),
                    buttons = {
                        {
                            {
                                text = _("Annulla"),
                                id = "close",
                                callback = function() UIManager:close(dlg) end,
                            },
                            {
                                text = _("Chiedi"),
                                is_enter_default = true,
                                callback = function()
                                    local q = dlg:getInputText()
                                    UIManager:close(dlg)
                                    self:runAI("ask", txt, q)
                                end,
                            },
                        },
                    },
                }
                UIManager:show(dlg)
                dlg:onShowKeyboard()
            end,
        }
    end)
end

function MinifluxSync:addToMainMenu(menu_items)
    local sub = {
        {
            text = _("Home (Libri / Edicola RSS)"),
            callback = function() self:showHomeLauncher() end,
        },
        {
            text = _("Apri App Edicola RSS"),
            callback = function() self:openRssApp() end,
        },
        {
            text = _("Apri I miei Libri"),
            callback = function() self:openBooksApp() end,
            separator = true,
        },
        {
            text = _("Sincronizza RSS ora"),
            callback = function() self:triggerSync() end,
        },
        {
            text = _("Genera Rassegna del Giorno"),
            callback = function() self:triggerDaily() end,
            separator = true,
        },
        {
            text = _("Apri Home all'avvio"),
            checked_func = function() return self:isHomeOnBootEnabled() end,
            callback = function()
                local cur = self:isHomeOnBootEnabled()
                G_reader_settings:saveSetting("edicola_home_on_boot", not cur)
                G_reader_settings:flush()
            end,
        },
    }
    if self.document then
        table.insert(sub, 4, {
            text = _("✓ Segna letto & Apri prossimo"),
            enabled_func = function() return self:currentEntryId() ~= nil end,
            callback = function() self:markCurrentReadAndGo(true) end,
        })
        table.insert(sub, 5, {
            text = _("✓ Segna letto & Torna a Edicola"),
            enabled_func = function() return self:currentEntryId() ~= nil end,
            callback = function() self:markCurrentReadAndGo(false) end,
        })
        table.insert(sub, 6, {
            text = _("★ Stella / Rimuovi stellina (Miniflux)"),
            enabled_func = function() return self:currentEntryId() ~= nil or self:currentChapterTitle() ~= nil end,
            callback = function() self:toggleCurrentStar() end,
        })
    end
    menu_items.minifluxsync = {
        text = _("Edicola & Home"),
        sorting_hint = "tools",
        sub_item_table = sub,
    }
end

return MinifluxSync
