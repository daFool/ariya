select
        price
        , kaupunki
        , leveysaste
        , pituusaste
        , osoite
        , operaattori
        , count(*) as latauspisteita
from
        vmEvses_tariffs_ariya
where
        tyyppi = 'ENERGY'
        and price > 0
        and kaupunki in ('Helsinki', 'Espoo', 'Kauniainen', 'Vantaa')
--        and operaattori='ABC'
group by price, kaupunki, leveysaste, pituusaste, osoite, operaattori
order by price asc