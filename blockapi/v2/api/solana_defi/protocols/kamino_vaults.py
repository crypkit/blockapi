"""Kamino Earn vaults (kvault program): shares valued in the vault's token.

Shares are an SPL token: held in the wallet (DEPOSITED; claimed via
`claims_mint`, so SolanaApi drops them) or staked in a Kamino farm (STAKED).
tokens = shares * AUM / shares issued, where AUM = idle tokens + every
allocation's ctokens at the klend deposit rate (projected to now, as in
`kamino_lend`) - pending fees; Kamino's API `tokensPerShare` computes the same.

Farm stakes come from one gPA of the owner's farm `UserState`s; only farms whose
staked token is a kVault's shares mint count. Delegated farms mirror positions
held elsewhere (e.g. klend obligations), so they are skipped. Farm rewards and
other Kamino farms (e.g. KMNO staking) are not covered.
"""

from collections import defaultdict
from decimal import Decimal
from functools import cache

import base58

from blockapi.v2.api.solana_defi.base import (
    Decoder,
    DecoderLayoutError,
    RawAccount,
    expect,
    item,
    make_pool,
)
from blockapi.v2.api.solana_defi.layout import Reader
from blockapi.v2.api.solana_defi.pda import anchor_discriminator, find_program_address
from blockapi.v2.api.solana_defi.protocols.kamino_lend import (
    NULL,
    SF,
    TOKEN_PROGRAMS,
    decode_held,
    decode_reserve,
    load,
    shared,
    wallet_receipts,
)
from blockapi.v2.api.solana_defi.rpc import memcmp
from blockapi.v2.models import AssetType, Protocol

PROGRAM = 'KvauGMspG5k6rtzrqqn7WNn3oZdyKqLKwK2XWQ8FLjd'
FARMS = 'FarmsPZpWu9i7Kky8tPN37rs2TpmMrAZrC7S7vJa91Hr'
VAULT_DISC = anchor_discriminator('account', 'VaultState')
VAULT_SIZE = 62552
FARM_DISC = anchor_discriminator('account', 'FarmState')
FARM_SIZE = 8336
USER_DISC = anchor_discriminator('account', 'UserState')
USER_SIZE = 920
WAD = 10**18
ALLOCATIONS, ALLOCATION_SIZE = 25, 2160

# shortcut: vaults with shares issued on 2026-12-01
# (research/scripts/kamino_r4_snapshot.py). A shares mint's authority is the
# vault's PDA(['authority', vault]), so the mint alone does not name the vault;
# wallet shares of a newer vault stay plain wallet tokens (its farm stakes are
# still found). Regenerate, or derive from a cached vault gPA once `claims_mint`
# can read the chain.
VAULTS = """
27SGFem5BtNTWnJ2W6fagBQ6TAf56aamokzPCYC4UwUC
2BEYDYJFQWHkfVHrA4r9fPnfBm1nguqmgoMBfzrWnBDP
2PYUgTjn8MGLCrFKeZXievVkv6wJBpye9kaYmNQGo8Ym
2QRjX5WLjpzXs7odexqzRGM71SReSEyQ7mHZJT8qqkhq
2Qxsj1hi95avkp7sANDmbVT5TwqRPGsutuvJasJK9xL7
2TNCzzYJt3uHmpFpqeeJkza4pQUK9xoLa79DJH9AdgGA
2Z6C84pCc2ri8t39jvRCXnTGFQqUJf1mMpUMtpeFfhyB
2eCcHyUfFmiLX5RnNY21Qfndqww7TmwaKBgNXX5Unu7o
2jHAFqwdiw4UyTfcMghdfdkupL6TJ6Fmk6ApsP6kjYSa
2jbhtZMoH8RCC2xkpDHCq1DHvpJnFebNwX6qG68pZnWz
2uCaaSmJ2jYxzUKjaUevtdwFtm68KRyE8RaAvoUvxoLb
31fn1DjLHYHACSS3H44HDGSbi4H9LVsjwBY54EqHLzKV
3DBvs2MraKsXoLdSGsQDue3RUQKxM6dp5KWWC6PWtUcg
3DP3MvjjzF2rCDd9Gmx5UzPHtSfraE7nsD4DKusdYGXN
3K6av5FLrRhYU32pbMTAGmyueoeZSSFZ254jcq5cwNjf
3SMNuqK7m13KorY9gX8DzjQAVXGbhgRVni65Pk6LTBgC
3UDmZki6bqjyXZuvniiR3pgjkZdhSeaeob8NjiovxgP7
3YAfj15bXzLyAs7ph7WP3asiQiTEr21CVa3N6GnxchCT
4BpPocMAawKYZogpaM4miyyxMQW3h49mLEhUEruFmhie
4FeaCQiVkJ9TVrcoNx4ipoA517qtLcdpzBj2ZyF8zZ6T
4GxHjXWwW8DzHf979b7WVPnfTqKJQxvoT2hg7RbCfJPB
4HQyRRyrLwPku3f6yAZncYwYZEusWfrrawYYBiiidp1X
4KJQyhzXLk7vacbgCiYZYK2rRma4ejgF5LTdhoh3DxUT
4TwKA9JXEGeLEpAPLoarhSQoQwoiu12dkDCjSuVvHQUf
4dUHTkDF6DiT1gDuehWeTzm6QpDoi2mnGbBXJB81BmZo
4nSLdYhBbBUpDqNHh2yCrgAEZdjCJQZhTZLjGd87GJSG
4nt9sW5EmcPUrY89cRAwXQhibnNGG3d8krrgh7wpXzjB
553nSSKs55gC4LMjSEZWGSbtx5rriqu5mVhNwaNKWiSt
5LQJMjzh9KsU6RJGHmW4L6M2AjRPjbfY7h8Vn7sae8MG
5SGXWx2fX6bvkqipCciT3TYzKVPJXU1Ww7kLkeUhJfaC
5TiQG36cUvPCWT8hbUKfQiP2NABs8opQN1AuhwahGotM
5XozZrn24x5aChERGTa8CBLMkonppNaNTNeVrU811mYF
5YxwKgsvyTdT8q2CBgwA4L9BKbnKNrB66K9wUzij5wH
5gzy3GiGVeeQ1ra52cUS65q1dWdn7LmJUYbrvQmP8wEs
5kfkpQZ6AkQgizHVThqkxD4J3db2i7pE3mHdPNRbx7jr
5mGiomoR4Mwg4oUVkLdPhWcb95rM17WxCfvER9qLfpoG
5vonSB3wRk2DZsjaA1MMxqRqMBFME8hJYZsSCfBGjbSd
63Zb4pEPxobnYV2Vyb8j59oGp8avZ1Enuek14zxTDRRx
651B9f7qgi3nchBo2vGRDcWo3a7GjUwigeD2kVzuMP91
67dqmR76uAbjX6e81A1ganKv3ou31WUMEdeWJkwVfeXy
68sSf625uV2xXH63RLA7ojRFznRdAAufJo7WW72q6uwR
69SL9uwN6EBoaAQibpHymJ9YTMrRpHxwPB88xAXMcyWJ
6A1XXrYsffSXERFoHrcVMws2WR19EQD4s2sK32LDX2jU
6AkyQfVJ3n5PR1eVycSMokENFd3bsdSy1E6bXTooQLJE
6KQJTv6nApxtEbRrJUFwXPhrPQoCMTyZtGgJXRMLPaBU
6Le249Uo71Xj98TuCrzkqzCevs2ZAPo6hyqR3rWoxRHv
6VC5FBFuRhJdfXMiAQzhqVmdWwUx9az1hwhe4WdjdkVy
6mrbfWrZbSyDYURPViwZitXoMvZpW6K7ACbxcrgKzhC5
7A4uJZHqMjYiA6dzxuxydhp4raAUzEwdU3fExbkd8wqE
7PRLHH89kyKxzYLirPcDVaRUsMBXauieC2J8PKAugZuC
7SUh4QJjtV1snwUngXJDxJneroULDpRzbsJn6esCcC1a
7VCcBuW7R5DR741WUCebzda9HtQ3UqGuZANP9s7bxWUm
7cYGMEwQKhdYdugAyQBEqtwG6KhHyuEDcgUrdfGaV6qV
7grPoQCXHgZwaBTNFcQjadWnSEP1zvb1EMtQPgTEE9sR
7p5PczFqftBcyfgWkozHiVEQEtK9yeDXbXwQFkxenh7C
81n3ZhCjV8VQhBbc7bV3GjXWXTtmV4zakuS4NvZkfFLR
8231K1RGhd59HJ3tVr2TC75oMdP9S5b7nGCaXQ6mPmht
83HpvAPTtySFTpf7jgPccfvR9regiisW4T5CgvbwPnWD
8AMY55aBV8JboErk4H4hzCsiApnxKxnFtpKi9t8qMTH
8GuzudfsGLTD2Zh3oZXcksytocQ5SYZfy3mctzupKcjL
8VoxRCLSAh791MWpsYYkgbWJoek55hkiU3aHE3VQadBv
8qV54zrW2piQgBbVaUUtGajf4KuVDKLUDquHv9VZBfS7
8sJ2s1ggnU8E5bfA65Fx1NjN2zCnrmw43BFVHLSBabDF
8wDtedCoYq2dH9UT1CoDC21v6kPHe32UNydhcvA8U9VS
91b1opzHNUQobfLZxGMNYT5qDRKoqV8FdsdQBmH4wBxy
9E69U4GzWhryRaPe8DYpco6Z9vTZY6gg8w6W2QsBACEj
9EnCUR9rwuiPFT8kHYBn5wgRYfGkQNGPf1ACtNpDLGGV
9N6rwA6X1f3i7kworobcJpbCJDqi28F455m6u9Huu1b4
9NXHZMavtamN2At1ektkDH7vVQYYwUoBHnrTkbXwqg3P
9RvLDPq6hRDMUEXmhbkm78yEzgCCHiUJQDJYtjFhfgxK
9UU9MxvJcYf2VZkx2MUVLUJG4Td1F3sq6hC1rNt2gUdz
9VqPY3VJQXjWonKpdp6ZwC1KBmhrxENdznBoGhuG6Uvz
9W9eaPtSouEC8tT4q64GrhEekJx5v99hZsm4rBW5gA1h
9XbgCTXmaZDdUndrEP6RqJpzeEjzTHEJuGnVLkakLHwU
9YuXoZig2sKdcWp4AdkNcQR9JJvFRxzF1Vj7cdzw1umn
9hV93cxGZGEhruZAM63BbtTCbCqGFGaQXoJ6EZaZTBDy
9mKSL3iYTJhfpxk8stcaMwP82zp72zQuscAamXegxXQZ
9oiKjzapqhTQgyAaB3LcwFnzLzx9dXDb4vsB97h6t2Fq
9ua7VST7YozfzRFyDDYNe6YEHy7to9t2RFqxPgBFuxT7
A1USdT5BhSBpWiH4W6oZeykCDr9vq56qXVkMFhZjN48o
A1USdsC4kypCgPw5dHAwmqDjfFKrtdVHtXLhDY9QvHQ3
A1USdzqDHmw5oz97AkqAGLxEQZfFjASZFuy4T6Qdvnpo
A1so1bPD3W1TfeFwboDh8yfAAVaVtcdAYBYCjhg2mJQ
A2pdumKPnjz4xEYL9A8fqEK2qtJMYmTLLCwHE3JcFQgL
A2wsxhA7pF4B2UKVfXocb6TAAP9ipfPJam6oMKgDE5BK
A3hTCWdnfV6uiQLxRmnv17EpiEtmc93v1AGQnWy44Mup
A3txsL2ZUXM9S6xqLNq62ZozK4ZhRKMDcB6WrzdRkTdv
ABCXqwrJSYgzFebkDfXCDWpronAbZd3ZiuWAxJmwuL2d
ABmpcwRqhKUN9i62zh9D5EqkPzYcn9aMAZMcigeLP5ZG
ACoHSuCffsMhuhvxjVjXvgpZuubTToRyaPSwBAV12ZKE
ADcgKvst9u9qRXgSCxg2eZtqKNYPuMbfqjntaLepxwE5
AJ4L8MHYYKLVvaTnnNbwnFFqwc5socTzPw39UfrQD1dJ
AKQxjmzS3MGHwUSpUKtb332PJp6gYq3Z3gUMB5obPq6h
ALKqf4UWouMsRkKAdVM1RWyAL4B8JqvJPXaauUYSeCku
AM84113iFfuLJXDBXx4t8Y1ZcgWv8Qgy8fnwmjkp3uth
AMyDXbokBzEfoxRYSwVANJksMQREmrVzLGA5WXtX6MSQ
AQA4pTEfUfhfoasAt1jJ935rW3RrbSTy1JaBB711eweK
AV6a9pv7FZoSnJmzgS5q1hTMm3VGvknpKC95veuVGC4Q
AroYV8k28xsPnKu99oiqYp1pWTYbBEkYakvfJtXpsTd
Ax7oUMckVS8amiQfYyqRqRyZNxfhRhveKWcUixZPTGv9
B2Lgk7i468Epkwpg8YtRyWkr87GENZwsgQmX8qEjryHa
B5DzUixRFpQU6DXcUtYKcjKvD6AutWbtoKJxUTMiqsKR
B5pjfZAiKjyUEuqB2694NHrsjcaM67uuJaWqjzTVtzR6
B6dPz9dQAXsHMFHQT52yafkFGVseRQ5wg8LcXs14KCvn
BEEfo7xwgK2ZP13Pxo7qqTPzAteKJmXjVWtMWcXSvbn2
BFy9WWmKRp9T33gGYy17AQ2y5Y8jifUQhcpfEnvd7MUZ
BHRQTK6WTxC4PkCUWCC8xTQX8QjckdjhBkgkn9KmbzRt
BLqxD4ALh7cMBy53E3UAU6W96cFQkcdTNnyQH1Ao3ETA
BMB5mwdZ9t7Xdn5i8PgZuBp2V2KFY1LwXVKYtSofedbF
BQ4P3SNg9xN3heQH87eGn5uRwE4hgUcuN78Ym8jsLEDn
BQXRcQgURipHUKZoggu3u5KtCEzRu7Q5Dfpq2E8m6tPW
BRXLfFa5bCDA2uLVJYodpsV6xfVX32Gtj4PCGHLypnu2
BYcYyxpxWmcfQn3QjZi1yyZKzLfDt5N8cCn1r25r8XyV
BjXi3xV7KacfBemTKTC5WkqRcxgpuJRg2xgZyFLUJPQp
BoZDRc1RDY9FzUZZ19WT4GbtTnnbXQ8AGSU5ByEw3ut5
BojTFsAsnDJZijvijLuC1Bbt2nQ121iNbSry13DmHFDi
BqBsS4myH82S4yfqeKjXSF7yErWwSi5WTshSzKmHQgzw
BqLnPGQ3RqpywqVF3yydGMii69HmZFZ1htaedQY45KgL
BrjL8ER67zuczjnK2KyWT6ranqdWiVNZVvgEJAzbHQSW
C7NLXPyckXt9stUThpRPoKpHK8bpp96UR4WhmrAWiV2z
C9bRjx23wxdxtKxamaV4bjwzRnb7xq8crTHUQsChXKMD
CBbu8WNrk5AQ6uxUokEvMyAAD17Zhi3fEc91cLCJDAbG
CEGA5ps5JvDjYrp6a3RbzJypanxwFzZ3PW5T7MrpdzCC
CFNjGEadah48B2EJCUryuwKrxZnNSxk3EZQYDExg1WCq
CPuJuzdLjELJMA2uwvnaatmPCPuXpFcpsAu3GRNVsZxm
CdE1i6qvMc8y3g3q7Dxnbb3GR6rjydxzqeHu2nvqhQnp
CfXX1Ptq76TP2e9AzBF6jGrusMfsqj1iMWPG1EPaHRXs
CfbM5dMBYgPnm3TVXb6XE1sLQCbA4UsELm4XEq2zuRoV
CmHQXLb6CVCzALBpBnQj39iZK1S41q4yAU1o8aQdwoNb
CnaFi6Lv6irJrfHgCkAEoPhToALFaMrUg7oy4iFffPmf
CqtWbhqkYnTEUTuSHcwXdYcJnsouiBKozDnsgrWfZ2qP
CsjbMCJounvmUsesg64DqBATS1VdvES4a855M2W1Zspq
CwptesNGAXj8S3aRsFHtUomb5zqAA1tMJBYkQVLJjXmd
D1XVxx4ur7kiSgpuerUmoJXvZ3yEBFZWPx1uN7qBADFb
DDGwNWBtEMyQQcBcv4JU6XebGcFZLRkorr2XXbmFCMxw
DJbRxuBckoJpFVUNtWx94NghcthfGaRV5NRmEazUaddE
DM5ECR3UY28yFhnqvGu7RTducR9k9oVgYXJ7foB3PydK
DWSXb18xZApz29vnQpgR2m6MynCT7PznaXt7Ut7M7KaP
DX7XaG8ZExDM7nckTcsRCocG4k2hgQ4Lc5jgYBnQGtVV
DXbXeXu6CvpaYyS6xZLLJ1DhaEiQPjcCbDzcE6cD1nMT
DcCRSdUMgAt6ZMeuL4BJAsZmJgND2LQd74Zq4z6ckhpg
Dddb7dfLQHMNyGWgLWW7Tz5d5xT7e89xhwM5TXeYKrb5
Du5iFmtumxiY6omao9tpce7WfPaGhtC64ACPbakVqggP
DwW94UFy8DLkBAXc8we2gKjCiMTiNPrudwtC98mgm9UW
DxiBEcT2B35nCxnYSaCeDnUv8YmXw3Fxa1YyVB9iGzFB
EDRHY6cr9znvHBryGKXNvfKYuJBLSQKFahYDR8y1dJoE
EGwX9i892ShkAii8TAApjCzuaZHVyoVgMSLyLHibGDpz
EPC2N3AAv84P9TKsnDt2x41p6T7c5vTewBhQbh4RVx4r
EVnGGjvMWs8sJfXzEErv6xD9m8fC7s4e3HA7tneTpCL7
Ecoi4R3N6c7pcCJdFirxeRjh4njxEZAFi2wwTsmPF4M6
En8WsdGBLXn75E12kio6iFKKExyHyytNUtjew9vw8qU9
EruEC4x4pUURLBuaYM4Z33XnHutQJy3ZMMhbk9V4JSK2
EsUXF9ZBWyynTxahjnTh8Fk7Tj4HgcuyD47AatYp573q
EyDGVFtNsT6jpfR5qXp3igiDvbbgaCLTFmCYHeVucW5G
F2mZVDDSEC1HbaBxkGKiUvRYCQCL2NrDBhLu8WFbeJxP
F7fAPfx2JjuPbj2z2Aw3TjHNqCDXkfPZmwvsgafsH31X
FKe5wLNCMhMZossM6prviFub3J4zXAVGKvGUSt1ivtyG
FPQNECVaw9qCHTJ7JRQXQUV94YffmhX3he5khUgx4m3j
FWcZUkWPCSWjBH16nAYMQtJjHZuDmmtkd4KHnDTUc7su
FZo8Ayksu92CimZbePwaRxcMzYCEEzVwK9by3nunCS6z
FaACXdMcKuLijkUHiVxEjDVr9sUxwzFZF1Wzf1JrbZer
FaHxxB3DdGdbXFS1H75j6oUudggawWfaNWshFie7LATD
Fbhrf6xPirCdsNnrbLaDeoPXntnNCV8camYf5aLEnMK1
FrbYCe1HA8B6Z2LiMxVPXqdXcmAghA4Tk4n97X1GdcQd
FwkBMuwfgs9H6L78vaPmth5EqaHFKoA5nAePdeK7rtkB
FxyZS4LBN4TUeSrKiBvGVMhpTDfNFKhrYonbYNPfagWh
FyPkCfc2o7AEepuQ2HGQF8oaJ65CNCQDCSexCDNqhWfU
G3GjPjFCnuN91USw4Gg2VZZ5kJFn5mGYTGFsqKRnd3uV
G8JiUbbC1Gxm4qKtaXqvbz88EHQa5z6MUrpQCYpgqoN5
GEodMsAREMV4JdKs1yUCTKpz4EtzxKoSDeM3NZkG1RRk
GFXX24s8VKbyxtQMx7pUDmK2sMFCnorQhtKuVoGqEdTZ
GFiW6edsrtHZd4Vnz2qTSurVasRrgKrXE1ouHNtCVsft
GNfFbangiwJd2tMXHfEdw9fURLog7TarUVXBDk6hbyTE
GUeARXP9tKiaRmkDa5bWdAwQrnFjKYQYD2kY4GFT5mwb
GWw7wWzQEPEe7Wo9G7Tq5wQYruRSXm77j7Gf87v2JhSL
GrkqoaQfjhWDY8AiFoxub8g8aMxEUTgoyNmVvnzWd24y
H853Wxjphq8KmktFp3sN9mJYucdFkriL3yCJEH8Qysg6
H8G7RGpv64w3L3XRMTusqfwbEFmbVkyuhyMoqjgWc22F
HAQhKTRRsbfgcud9t6GCUHn7gxnQbz8kb3dH3EEjNr94
HDsayqAsDWy3QvANGqh2yNraqcD8Fnjgh73Mhb3WRS5E
HDyfs8rVYTgb3E5JTaS3TP3PqM7Ki4doH2A8x6q2Moq
HJFEPRRRLBfJBfSJaC69r3nMYskViL9Yy1QLLAqjvnW
HJdCo3mq4tuRZoRLWgqRwVoqtm44V1z3Jf4xuz3LwpQr
HV2XMHoNawRw94CHD89GXrF6qJkYs5QnFWWyrhNvVLYt
HWxKJSoTF469LUWDG19RwQ3DWzivTHt5D2nFaMjVJw9a
HZieseKR6dMN83k6xVgyDUZzfsCyZXEAzmYYeUBWcwFy
HaZhR2p81yu6Rzv3nerDx3z3tCTbToVPufj9MGi6S24m
HoffqVZUNGGpEAhE42E1DqNYSwJjCkorfgiBN6NpT2or
HptboyAsrs3xPQUMDT31gHLW3tzrq6p6As56EK7VXMcL
HuZpoPW9VhHa35UbHjoXNjfmpfbsTVLabojQiL7v7N4v
J1KrFshmxYftkxWp8ZEr5ubZhsVcjW6tSsPCEMmXwX3H
JDmkiqvtyAqAsqrLGDgVH2GesbRAAMJCoQtqiyWx82bF
JEpBtESBvgsWXnpKgKxGj3onU3nhpehZioPkU13NFQu
JffZcUCtWSyH4JZAz5Q9EXX3VerFbT9FkhAdsHKi4kF
KEE1BuHBvUoL1cQQGXL5Wx3gab4N9rB7drzCG44nPAt
NSSESC5s9Mk7uhUg7hdRiEeNaz7FQmZveJseF62Zjbc
PbCqw9qVusKyMbfdYRF5EG2rJPbr3nh3cb9FKg6xHcj
QAYtEKciq4gc42K683rTaWu3JxqceA7JkEkZxwWUWBo
QLXnZTg2aciC3cCXjFE9jP6xDNBqS48sMFuBzG5nhaE
RdGgPu3kpU1RQtNW8R6cQSPcKo7uVqUzwHBsuGRok2M
USX2MAgmBpjNncSccFjaDV2uoc7BjXHDwGpUPqLQqsp
Zj2PViXXESnijVaBg1oQ78WbZA34sMDEsVRLempEWz8
j23qoDqD8yZjq7MgfxN5s2xKDFjnZYZooYdDBa6q2d9
qoCFKVrNfFCJKxEaLBbXrWNpeMT2xyfUEjFqMyddheA
""".split()


@cache
def vault_authorities() -> dict[str, str]:
    """shares mint authority -> vault"""
    return {
        find_program_address([b'authority', base58.b58decode(v)], PROGRAM)[0]: v
        for v in VAULTS
    }


def vault_shares_mint(account: RawAccount) -> str:
    expect(account, VAULT_DISC, VAULT_SIZE)
    return Reader(account.data, 184).pubkey()


def vault_reserves(account: RawAccount) -> list[tuple[str, int]]:
    """(reserve, ctokens) of the vault's allocations."""
    r = Reader(account.data)
    out = []
    for i in range(ALLOCATIONS):
        reserve = r.at(312 + i * ALLOCATION_SIZE).pubkey()
        if reserve != NULL:
            out.append((reserve, r.at(312 + i * ALLOCATION_SIZE + 1104).u64()))
    return out


def decode_user(account: RawAccount, owner: str) -> tuple[str, bool, int, int]:
    """(farm, delegated, active stake scaled, pending tokens scaled)."""
    expect(account, USER_DISC, USER_SIZE)
    r = Reader(account.data, 16)
    farm, user = r.pubkey(), r.pubkey()
    if user != owner:
        raise DecoderLayoutError(f'{account.pubkey}: farm user != {owner}')
    delegated = r.bool()
    active, pending_deposit = r.at(408).u128(), r.u128()
    pending_withdrawal = r.at(448).u128()
    return farm, delegated, active, pending_deposit + pending_withdrawal


def staked_vault(farm: RawAccount, shares_vaults: dict[str, str]):
    """(vault, total staked, total active stake scaled) if the farm stakes kVault
    shares and is not delegated, else None."""
    expect(farm, FARM_DISC, FARM_SIZE)
    r = Reader(farm.data)
    mint = r.at(72).pubkey()
    if r.at(7362).bool() or mint not in shares_vaults:
        return None
    return shares_vaults[mint], r.at(7248).u64(), r.at(7408).u128()


class KaminoVaultsDecoder(Decoder):
    protocol = Protocol.from_api(
        protocol_id='sol_kamino_vault',
        chain='sol',
        name='Kamino Vaults',
        site_url='https://app.kamino.finance/earn',
        user_deposit=0,
        has_supported_portfolio=True,
    )
    program_ids = (PROGRAM, FARMS)

    def claims_mint(self, mint, info):
        return bool(info.decimals) and info.mint_authority in vault_authorities()

    def fetch(self, rpc, owner, ctx):
        users = []
        for account in rpc.get_program_accounts(
            FARMS, [memcmp(0, USER_DISC), memcmp(48, owner)]
        ):
            _, delegated, active, pending = decode_user(account, owner)
            if (active or pending) and not delegated:
                users.append(account)
        held = wallet_receipts(owner, ctx, self.claims_mint)
        if not users and not held:
            return {}
        farms = {decode_user(u, owner)[0] for u in users}
        load(rpc, ctx, farms)
        staked_mints = {Reader(shared(ctx, f).data, 72).pubkey() for f in farms}
        mints = staked_mints | {decode_held(a, owner)[0] for a in held}
        authorities = vault_authorities()
        vaults = {
            authorities[info.mint_authority]
            for info in ctx.mints(mints).values()
            if info.mint_authority in authorities
        }
        # A farm of a vault newer than VAULTS still names it (`vaultId`).
        vaults.update(Reader(shared(ctx, f).data, 7680).pubkey() for f in farms)
        load(rpc, ctx, vaults - {NULL})
        vaults = {
            v
            for v in vaults
            if v in ctx.shared
            and ctx.shared[v].owner == PROGRAM
            and ctx.shared[v].data.startswith(VAULT_DISC)
        }
        load(rpc, ctx, {r for v in vaults for r, _ in vault_reserves(shared(ctx, v))})
        return {a.pubkey: a for a in users + held}

    def parse(self, owner, accounts, ctx):
        shares_vaults = {
            vault_shares_mint(a): pk
            for pk, a in ctx.shared.items()
            if a.owner == PROGRAM and a.data.startswith(VAULT_DISC)
        }
        shares = defaultdict(lambda: defaultdict(Decimal))  # vault -> type -> raw
        for account in accounts.values():
            if account.owner in TOKEN_PROGRAMS:
                mint, amount = decode_held(account, owner)
                if mint not in shares_vaults:
                    raise DecoderLayoutError(f'vault of shares mint {mint} not fetched')
                shares[shares_vaults[mint]][AssetType.DEPOSITED] += amount
                continue
            farm_pk, delegated, active, pending = decode_user(account, owner)
            staked = staked_vault(shared(ctx, farm_pk), shares_vaults)
            if delegated or not staked:
                continue
            vault, total_staked, total_active = staked
            # Stake units -> tokens at the farm's own rate (total staked / total
            # stake); pending (warmup, cooldown) amounts are tokens scaled by 1e18.
            if total_active:
                pending += Decimal(active) * total_staked * WAD / total_active
            shares[vault][AssetType.STAKED] += Decimal(pending) / WAD

        pools = []
        for vault_pk, parts in sorted(shares.items()):
            account = shared(ctx, vault_pk)
            expect(account, VAULT_DISC, VAULT_SIZE)
            r = Reader(account.data, 80)
            token_mint = r.pubkey()
            available, issued = r.at(224).u64(), r.u64()
            pending_fees = r.at(296).u128()
            if not issued:
                raise DecoderLayoutError(f'{vault_pk}: shares held but none issued')
            aum = available - Decimal(pending_fees) / SF
            for reserve_pk, ctokens in vault_reserves(account):
                aum += decode_reserve(shared(ctx, reserve_pk), ctx.now).deposit(ctokens)
            items = []
            for asset_type, amount in parts.items():
                tokens = int(amount * aum / issued)
                if tokens > 0:
                    items.append(item(token_mint, tokens, asset_type, ctx))
            if items:
                name = r.at(58528).bytes(40).rstrip(b'\0').decode('utf-8', 'replace')
                pools.append(
                    make_pool(self.protocol, vault_pk, name.strip() or vault_pk, items)
                )
        return pools
