select
    shipment_id,
    order_id,
    carrier,
    cast(dispatch_ts as timestamp) as dispatch_ts,
    cast(delivery_ts as timestamp) as delivery_ts,
    cast(
        extract(epoch from cast(delivery_ts as timestamp) - cast(dispatch_ts as timestamp))
        / 3600 as integer
    ) as transit_hours,
    weight_kg,
    cost_usd
from raw_shipments
