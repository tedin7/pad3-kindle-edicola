-- Resolve the tablet relay each time the OPDS catalog is opened.
local userpatch = require("userpatch")
userpatch.registerPatchPluginFunc("opds", function(plugin)
    local original = plugin.loadSettings
    plugin.loadSettings = function(self, ...)
        original(self, ...)
        local f = io.open("settings/kindle-catalog-url.txt", "r")
        if not f then return end
        local url = f:read("*l")
        f:close()
        if not url or not url:match("^http://%d+%.%d+%.%d+%.%d+:18080/opds$") then return end
        local ok, auth = pcall(dofile, "settings/kindle-catalog-auth.lua")
        if not ok then return end
        local found = false
        for _, server in ipairs(self.servers) do
            if server.title == "Biblioteca Proxmox" then server.url = url; server.username = auth.username; server.password = auth.password; found = true end
        end
        if not found then table.insert(self.servers, 1, {title="Biblioteca Proxmox", url=url, username=auth.username, password=auth.password}) end
        self.updated = true
    end
end)
if not G_reader_settings:readSetting("kindle_catalog_setup_20261004") then
    G_reader_settings:saveSetting("download_dir", "/mnt/us/Books")
    G_reader_settings:saveSetting("kindle_catalog_setup_20261004", true)
    G_reader_settings:flush()
end
