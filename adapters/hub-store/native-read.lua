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
common.waitExec = function(executable, ...)
    local args = {...}
    local user = nixio.getenv('USER')
    local norm_user = norm_uid(user)
    local owner = access and norm_user ~= '' and norm_user == norm_uid(access.user_id) and norm_uid(args[2]) == norm_user
    local allowed = false
    for _, account in ipairs(access and access.allowed_users or {}) do
        if norm_uid(account) == norm_user then allowed = true end
    end
    local command = executable == 'plugincenter' and args[1] == '-u'
    local is_list = command and #args == 3 and args[3] == 'list'
    local is_info = command and #args == 5 and args[3] == '-p' and args[4] == 'pluginhub' and args[5] == 'info'
    local entry = owner and allowed and (is_list or is_info) and descriptor
    if entry and is_info then
        return 'exited', 0, json.stringify({code = 0, data = entry})
    end
    local status, code, output = original(executable, ...)
    if entry and is_list and code == 0 then
        local result = json.parse(output)
        if result and result.code == 0 and type(result.data) == 'table' then
            result.data.pluginhub = entry
            output = json.stringify(result)
        end
    end
    return status, code, output
end

-- The synthetic entry is withdrawn by this project, not firmware uninstall.
local plugins = require 'luci.function.NasPluginCenter'
for _, name in ipairs({'plugin_list', 'plugin_control', '_get_plugin_list'}) do
    local handler = plugins[name]
    plugins[name] = function(...)
        local args = {...}
        if name == 'plugin_control' and args[2] == 'pluginhub' and args[1] ~= 'info' then
            return {code = 2102}
        end
        local result = handler(...)
        if type(result) == 'table' then
            if result.data and result.data.pluginhub then result.data.pluginhub.removable = false end
            if result.data and result.data.info and result.data.info.plugin == 'pluginhub' then result.data.removable = false end
            if name == '_get_plugin_list' then
                for _, app in ipairs(result) do
                    if app.plugin == 'pluginhub' then
                        -- Desktop concatenates non-removable get_app_list apps with
                        -- plugin_list entries. Classify this feed as a plugin to avoid
                        -- rendering it twice; plugin_control still rejects uninstall.
                        app.removable = tonumber(nixio.getenv('DEV_TYPE')) ~= 1
                    end
                end
            end
        end
        return result
    end
end
