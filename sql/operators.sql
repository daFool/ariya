select nimi, lkm, o.party_id from 
(
select 
        party_id
        , count(*) as lkm 

from 
        locations
--where
--        city = 'Helsinki'
group by
        party_id
) as l
join 
(
select
        "name" as nimi
        , party_id
from
        operators
) as o
on l.party_id = o.party_id        
order by lkm desc