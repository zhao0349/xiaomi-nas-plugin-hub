#!/usr/bin/lua
-- Keep the firmware dispatcher and its authentication; extend only plugin reads.
require 'luci.cacheloader'
dofile('/data/plugin/plugin-hub/current/adapters/hub-store/native-read.lua')
require 'luci.sgi.cgi'
luci.dispatcher.indexcache = '/tmp/luci-indexcache'
luci.sgi.cgi.run()
