-- select * from tariffs limit 100;

select o.name, t.halvin, t.kallein, t.ka from (
with pr as (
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
CROSS JOIN LATERAL jsonb_array_elements(e.element -> 'priceComponents') AS pc
)
select 
        min(pr.price) as "halvin"
        , max(pr.price) as "kallein"
        , avg(pr.price) as "ka"
        , pr.party_id
from 
        pr 
where pr.tyyppi='ENERGY'
and pr.price > 0
group by pr.party_id
) as t
join operators as o
on t.party_id=o.party_id
order by ka asc