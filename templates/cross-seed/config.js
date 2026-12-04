// cross-seed config, rendered by nas-ansible (tasks/cross-seed.yml).
//
// Trial: save-only. cross-seed reads qBittorrent's torrents, searches TorrentLeech and Aither
// through Prowlarr, and saves the matching .torrent files into the output folder in /config
// instead of injecting them. It never writes to qBittorrent: the client is readonly.
//
// Every option is listed on purpose: a missing option takes cross-seed's fallback, which can
// differ from the default below (useClientTorrents falls back to false).
// https://www.cross-seed.org/docs/basics/options

module.exports = {
	apiKey: undefined, // the generated one: docker exec cross-seed cross-seed api-key

	torznab: [
		"http://prowlarr:9696/14/api?apikey={{ prowlarr.api_key }}", // TorrentLeech
		"http://prowlarr:9696/15/api?apikey={{ prowlarr.api_key }}", // Aither (API)
	],

	sonarr: [],
	radarr: [],
	host: "0.0.0.0",
	port: 2468,
	notificationWebhookUrls: [],

	// No credentials: qBittorrent skips auth for the media network (172.20.0.0/16), like it does
	// for Radarr and Sonarr.
	torrentClients: [
		"qbittorrent:readonly:http://{{ nginx.proxy.qbittorrent.host }}:{{ nginx.proxy.qbittorrent.port }}",
	],
	useClientTorrents: true,
	torrentDir: null,
	dataDirs: [],
	maxDataDepth: 2,

	// No linking: a cross-seed shares the original's files in place, so the archiver can move and
	// delete both as one torrent. Without linkDirs, cross-seed requires strict matching and no
	// season packs built from episodes.
	linkDirs: [],
	linkType: "hardlink",
	linkCategory: "cross-seed-link",
	flatLinking: false,
	matchMode: "strict",
	seasonFromEpisodes: null,

	action: "save", // switch to "inject" once the archiver groups cross-seeds
	outputDir: null, // the default output folder inside /config
	duplicateCategories: false,
	skipRecheck: true,
	autoResumeMaxDownload: 52428800,
	ignoreNonRelevantFilesToResume: false,

	includeSingleEpisodes: true, // Sonarr grabs single episodes too
	includeNonVideos: false, // skips the MAM ebooks and music
	fuzzySizeThreshold: 0.02,
	blockList: [],

	delay: 30,
	excludeOlder: "2 weeks",
	excludeRecentSearch: "3 days",
	rssCadence: "30 minutes",
	searchCadence: "1 day",
	snatchTimeout: "30 seconds",
	searchTimeout: "2 minutes",
	searchLimit: 400,
};
