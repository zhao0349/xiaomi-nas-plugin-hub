-- No registry writes: plugincenter cannot reconcile away this virtual entry.
local common = require 'luci.function.NasCommon'
local json = require 'luci.jsonc'
local nixio = require 'nixio'
local original = common.waitExec

local function read_json(path)
    local file = io.open(path, 'r')
    if not file then return nil end
    local value = json.parse(file:read('*a'))
    file:close()
    return value
end

local function norm_uid(val)
    if type(val) ~= 'string' or val == '' then return '' end
    if val:match('^u?[0-9]+$') then
        return 'u' .. val:gsub('^u', '')
    end
    return val
end

-- Load while CGI still runs as root, before LuCI may switch to the caller UID.
local access = read_json('/data/plugin/plugin-hub/native-access.json')
local descriptor = read_json('/data/plugin/plugin-hub/native-entry.json')
local raw_projections = read_json('/data/plugin/plugin-hub/native-projections.json')

local managed_entries = {}
local desktop_launchers
if type(descriptor) == 'table' then
    desktop_launchers = descriptor.desktopLaunchers
    descriptor.desktopLaunchers = nil
    managed_entries['pluginhub'] = descriptor
end
if type(raw_projections) == 'table' then
    if type(raw_projections.desktopLaunchers) == 'table' then
        desktop_launchers = desktop_launchers or {}
        for _, launcher in ipairs(raw_projections.desktopLaunchers) do
            desktop_launchers[#desktop_launchers + 1] = launcher
        end
    end
    for key, entry in pairs(raw_projections) do
        if type(key) == 'string' and key:match('^xmhub[a-z0-9]+$') and type(entry) == 'table' and type(entry.info) == 'table' and entry.info.plugin == key then
            managed_entries[key] = entry
        end
    end
end

local function owner_account()
    local user = norm_uid(nixio.getenv('USER'))
    if access and user ~= '' and user == norm_uid(access.user_id) then
        for _, account in ipairs(access.allowed_users or {}) do
            if norm_uid(account) == user then return user end
        end
    end
end

common.waitExec = function(executable, ...)
    local args = {...}
    local owner = owner_account() == norm_uid(args[2])
    local command = executable == 'plugincenter' and args[1] == '-u'
    local is_list = command and #args == 3 and args[3] == 'list'
    local is_info = command and #args == 5 and args[3] == '-p' and args[5] == 'info'
    local has_managed = next(managed_entries) ~= nil
    if owner and is_info then
        local info_entry = managed_entries[args[4]]
        if info_entry then
            return 'exited', 0, json.stringify({code = 0, data = info_entry})
        end
    end
    local status, code, output = original(executable, ...)
    if owner and has_managed and is_list and code == 0 then
        local result = json.parse(output)
        if result and result.code == 0 and type(result.data) == 'table' then
            for key, entry in pairs(managed_entries) do
                if result.data[key] == nil then
                    result.data[key] = entry
                end
            end
            output = json.stringify(result)
        end
    end
    return status, code, output
end

-- Windows caches window metadata on get_app_list but refreshes visible icons
-- from plugin_list. An unpinned launcher is cached without being displayed.
local plugins = require 'luci.function.NasPluginCenter'
local get_app_list = plugins.get_app_list
plugins.get_app_list = function(request)
    local result = get_app_list(request)
    local dev = tonumber(nixio.getenv('DEV_TYPE'))
    if (dev ~= 2 and dev ~= 3 and dev ~= 4)
        or nixio.getenv('PATH_INFO') ~= '/plugincenter/get_app_list'
        or (request and request.widget_only) or not owner_account()
        or type(desktop_launchers) ~= 'table' then return result end
    local apps = result and result.data and result.data.app
    if type(apps) ~= 'table' then return result end

    local seen_ids, seen_keys, plugin_root = {}, {}, nil
    for _, app in ipairs(apps) do
        seen_ids[tostring(app.id)] = true
        if app.plugin then seen_keys[app.plugin] = true end
        if app.plugin == 'pluginhub' and type(app.url) == 'string' then
            plugin_root = app.url:match('^(.-/)pluginhub/index%.html#/$')
        end
    end
    -- Respect the firmware's permissions and device filters on the Hub itself.
    if not plugin_root then return result end
    for _, launcher in ipairs(desktop_launchers) do
        if not seen_ids[tostring(launcher.id)] and not seen_keys[launcher.plugin] then
            local icon = plugin_root .. 'pluginhub/catalog/' .. launcher.icon
            apps[#apps + 1] = {
                id = launcher.id, plugin = launcher.plugin, name = launcher.name,
                type = 'plugin', installed = false, removable = true, widget = {},
                icon = icon, icon_l = icon,
                url = plugin_root .. launcher.plugin .. '/index.html#/',
            }
        end
    end
    return result
end

-- The synthetic entries are withdrawn or unpinned by this project, not firmware uninstall.
for _, name in ipairs({'plugin_list', 'plugin_control', '_get_plugin_list'}) do
    local handler = plugins[name]
    plugins[name] = function(...)
        local args = {...}
        if name == 'plugin_control' and managed_entries[args[2]] and args[1] ~= 'info' then
            return {code = 2102}
        end
        local result = handler(...)
        if type(result) == 'table' then
            if type(result.data) == 'table' then
                for key, _ in pairs(managed_entries) do
                    if result.data[key] then
                        result.data[key].removable = false
                    end
                end
                if type(result.data.info) == 'table' and managed_entries[result.data.info.plugin] then
                    result.data.removable = false
                end
            end
            if name == '_get_plugin_list' then
                for _, app in ipairs(result) do
                    if managed_entries[app.plugin] then
                        -- Mobile groups removable=false get_app_list items under base apps
                        -- and desktop concatenates them with plugin_list. Classify this feed
                        -- as a market plugin on all clients; plugin_list and plugin_control
                        -- still report removable=false and reject firmware uninstall.
                        app.removable = true
                    end
                end
            end
        end
        return result
    end
end
