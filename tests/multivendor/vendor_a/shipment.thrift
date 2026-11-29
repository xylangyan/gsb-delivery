include "route.thrift"
include "attachments/common.thrift"

struct Shipment {
    1: optional i64 shipment_id = 1,
    2: optional route.Route route,
    3: optional common.Money money,
}
