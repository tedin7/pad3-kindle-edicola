-- Reduce page-turn flashes, once; keep manual full refresh available.
local marker="kindle_comfort_refresh_20261004"
if G_reader_settings:isTrue(marker) then return end
local UIManager=require("ui/uimanager")
UIManager:setRefreshRate(12)
local LuaSettings=require("luasettings")
local DataStorage=require("datastorage")
local p=LuaSettings:open(DataStorage:getSettingsDir().."/profiles.lua")
local paper=p:readSetting("PAPER baseline")
if paper then paper.set_day_refresh_rate=12;p:saveSetting("PAPER baseline",paper) end
p:saveSetting("PAPER comfort",{settings={name="PAPER comfort",registered=true},set_day_refresh_rate=12})
p:flush()
G_reader_settings:saveSetting(marker,true)
G_reader_settings:flush()
