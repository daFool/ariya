-- drop materialized view vmEvses_tariffs_ariya;
create materialized view if not exists vmEvses_tariffs_ariya as
select 
        o.name as operaattori
        , l.city as kaupunki
        , l.street as osoite
        , e.max_power_kw as latausteho
        , ta.*
from
(select 
        party_id
        , location_id
        , max_power_kw
        , connector_standards
        , tariff_ids
        , removed_at
from 
        evses
where
        'IEC_62196_T2_COMBO' = any(connector_standards) 
        and removed_at isnull
        and cardinality(tariff_ids) > 0        
) as e
join 
operators o
on e.party_id = o.party_id
join
locations l
on e.location_id = l.location_id
join (
SELECT
    t.party_id
    ,t.tariff_id
    ,t.tariff_type
    ,pc ->> 'type'              AS tyyppi,
    (pc ->> 'price')::numeric  AS price,
    (pc ->> 'vat')::numeric    AS vat,
    (pc ->> 'stepSize')::int   AS step_size
FROM tariffs t
CROSS JOIN LATERAL jsonb_array_elements(t.elements) AS e(element)
CROSS JOIN LATERAL jsonb_array_elements(e.element -> 'priceComponents') AS pc) as ta
on ta.tariff_id = any(e.tariff_ids)
