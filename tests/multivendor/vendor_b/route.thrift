include "detail/catalog.thrift"

struct Route {
    1: optional i64 route_id = 100,
    2: optional catalog.Detail detail = {"level": catalog.Priority.EXPRESS, "code": 7},
}
