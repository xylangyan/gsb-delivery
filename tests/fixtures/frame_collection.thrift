namespace py gsb_frame_collection

// Local collection-station fixture for GSB1109-PERSONAL-60155.
// The three on-wire frames built by thriftpy2/frameindex_scenario.py use
// exactly these commands and field shapes.

struct CaptureRecord {
    1: required string site
    2: required i32 sequence
    3: optional string command_note
    4: optional list<string> tags
}

struct SwitchEvent {
    1: required string site
    2: required string from_volume
    3: required string to_volume
    4: optional i32 overlap_offset
}

struct SiteNotice {
    1: required string site
    2: required i32 outer_sequence
    3: optional string role
}

service CollectionIndexService {
    bool appendCapture(1: CaptureRecord record)
    bool markSwitch(1: SwitchEvent event)
    bool announceSite(1: SiteNotice notice)
}
