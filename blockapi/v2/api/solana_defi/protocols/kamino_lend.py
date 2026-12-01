"""Kamino Lend (klend): obligations in every market, every obligation type.

One program serves all lending markets, and multiply/leverage/fixed-rate
positions are obligations with another `tag`, so one gPA by owner finds them
all. Accounts are zero-copy, so offsets are fixed (on-chain IDL, klend 1.25).

Reserves are refreshed only when someone touches them, so interest is
projected from the reserve's `last_update` to now, the way the program's next
`refresh_reserve` would (`compound_interest` in klend `reserve.rs`).

Ctokens outside obligations are one pool per reserve: those queued in a
`WithdrawTicket` (DEPOSITED: a crank pays them out, there is no claim step) and
kTokens held in the wallet (LENDING; claimed via `claims_mint`, so SolanaApi
drops them from the wallet).

Not covered: farm rewards. kVaults are `kamino_vaults`.
"""

from collections import defaultdict
from datetime import datetime
from decimal import Decimal
from functools import cache

import attr
import base58

from blockapi.v2.api.solana import SolanaApi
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
from blockapi.v2.api.solana_defi.rpc import memcmp
from blockapi.v2.models import AssetType, Protocol

PROGRAM = 'KLend2g3cP87fffoy8q1mQqGKjrxjC8boSyAYavgmjD'
NULL = '11111111111111111111111111111111'
TOKEN_PROGRAMS = (SolanaApi.TOKEN_PROGRAM_ID, SolanaApi.TOKEN_2022_PROGRAM_ID)

OBLIGATION_DISC = anchor_discriminator('account', 'Obligation')
OBLIGATION_SIZE = 3344
RESERVE_DISC = anchor_discriminator('account', 'Reserve')
RESERVE_SIZE = 8624
MARKET_DISC = anchor_discriminator('account', 'LendingMarket')
MARKET_SIZE = 4664
TICKET_DISC = anchor_discriminator('account', 'WithdrawTicket')
TICKET_SIZE = 520

SF = 1 << 60  # `Sf` / BigFraction values carry 60 fractional bits
SLOTS_PER_YEAR = 63_072_000
SECONDS_PER_YEAR = 31_536_000
BASIS_PER_SLOT, BASIS_PER_SECOND = 0, 1  # config.interestRateBasis

# shortcut: markets with a reserve holding ctokens on 2026-12-01
# (research/scripts/kamino_r4_snapshot.py). A kToken's mint authority is its
# market's PDA(['lma', market]), so the mint alone does not name the market;
# kTokens of a newer market stay plain wallet tokens. Regenerate, or derive from
# a cached market gPA once `claims_mint` can read the chain.
MARKETS = """
13iJ9S8qW8VGG94qUapfe3zbjvfig8PPgbDyfgHY6UHL
256n4wx62jJM5p3CU7eZHdCTaNUubwv8wshn1GfYCQEq
2ES7sLgVt9U2eQcuSfKLTt1sEf5rnHvJTeWHi6YnDf5u
2XqjBVY1hQNqoihSVawnY1iXF57pp9KY9nwuh3FbFf3o
2dfsRv1NZeEEktGKVkjt9b68NrBCELZToC5LHjvPDk8e
2jhQAxCiHhP4kdG5YzgF6m8ZvrXVofTyMaLjzW6MH5WW
2k79fZy4QnW4bwj6gziCbjex71BfUSik25PhXgNPiynE
2zdB4XqpDCh1oVE8P3cKmbj3RUNQ1nXX4fLD8QRsF3mf
31psccTSNVGQNdp8WS2XgRrR6MWAwq61Nm1nDiydGLtX
32iFEVAr6EHxYJqDd6zjKygFU82DCwayxByMfvj7H14p
3C2ZWGhE1ZXZBnyhoomGYgDtucc5Gai3quFUJKh6MggK
3E3w52UW8BmhuUctvLn1XZfth1Gr3w9u7y8ac6gWMcB3
3EZEy7vBTJ8Q9PWxKwdLVULRdsvVLT51rpBG3gH1TSJ5
3FgMPrMmtBRzPVsjPdDXYvEJvc3R4pg1c3SmG95Tgznc
3N4UPRyG2jkzZjr5WUyMGr6hEKHsAsDAodWU2YFcfJHQ
3ZFAyX7voPpTtuquZWMBpP9KKobkGDsMeFftQ1RpojUU
3aUnPBJLWVy62i9jPt8WpVRm6KWuo2qBaWJmEJVdYywS
3g2iGWhMuJVy6T42RSYPcNjdHXxVuqBUiwU6rpRL56fg
3gBmyfpqHY8KZcyXXEr54ARTvp9Htqj61kFCTdUfSfdB
3hd61ZpG35tBwrmDvdmYVJoazC2mjJxHb6rEYEWs4QhH
3koBPZPPV4Ag4DPWCyTdAVGxzxABWw9vEZ9vX8sjbbM2
3o7NtijcHWfjetiXyJvuifLNgrCPm9NmazVqTTwuAPiB
3quHMCzCiitPJDaefha63C8T4v1NeHRzf7pm2Kareu3t
3tiR48uv5nEMkPoVQ36TzfXCMk7tkCW5TCAcRvin8ZnZ
45MBhfB6SNw2rRSWzUwBqG3e9JJnS6UWvDDdQvBsUnds
45N39UKq6DryQJLJ5rgtP21pyJRKZCMSmivXjvr7u5vo
47tfyEG9SsdEnUm9cw5kY9BXngQGqu3LBoop9j5uTAv8
494ipxXMEJAG9LG8WmgpeJsZpzTkYakgBxso386J6w6p
4UwtBqa8DDtcWV6nWFregeMVkGdfWfiYeFxoHaR2hm9c
4VFM9q7CFgjtKXGq1LTd7mYRndgDMe3X1yXu6VN8FFKg
4Vk35SqLHcbxqr1cwsa1WBxzrX5UJMJKuSoHdjNsvs6n
4XAxzYvQqUcxN1qdXV6Qsn1tfD19epbkg5Wkmo46L5Dq
4YDxzyFhSXVKc1o1u6ywHybwYSNHV7HS934dLBqmtfF7
4b1QxFd4Vsag4ycz7ptz4SUR6m1BDSuk58GoYjrMDJtT
4cvGzLUXHERzdyZt7inybCFDzooCNLHYEQD6GrmC8Fvf
4eZipogVsoGCA91CYz4FKMwtVUFsyBcGczQU2N8PhD2q
4iRHKGsTq3e4uut6e4PfyV9AEbNuXaMu9JaSP378p9qy
4mJoAdrxZELq6ZULr1tKboJD1X2nXiWze4nM4oEvzcwR
4pEmnimmqXkx9dRbQdLCGuYu9ZhhATjhTkC9wu9ezKUc
4w9znTszA9cEWEuuXuEtUmQrtCmwLPw31kjWhzQKydhp
52FSGeeokLpgvgAMdqxyt5Hoc2TbUYj5b8yxrEdZ37Vf
5QyQytKZSK3HoVN1U38B2MAVUcrHgywu9rRKJwvp2rQ3
5UQZbR5geHGuYY1EWQeu2W6iHtX8coR7HE16K7gBZAcA
5VoUEnRmgGy6zw8WPyJPnsTbTGNfX8H6KYkc5To7F9hS
5Z1KYYDhQXtHobRhXnffVJStezfgjXoT92LeGvMBHyxG
5bG6yD8pCDnDcWQ3PAKpYu6wF9EuAqtjxG4ZFg5usYup
5f6NyDCtUvkEByNM8fm4dtcrX1CgZuUMxM4fuRe9b3Bs
5o3y37r1VuRXTaG5APnp76re1pWXyV7K7158ppEfqJhn
5pzmx3ZTUF1dYpBNxenvR5UuEtUESRHrzZZZ3UrptwBt
5wJeMrUYECGq41fxRESKALVcHnNX26TAWy4W98yULsua
5wzUM5v4GQzGLc5ZXG4fmGbxJu9UMJRU2nHz6zcE1BxN
5zLhTfoB8REn7pwvxpwtSi3VTrmQxYByyE4mRyyjViDc
5zyaPPU4vMJHMpJfKQfvVCRVpr3ctPNTth66GiQviunX
6Lk6V385WHXJymr85bxxNxhXxt7dpTzHfhr5QMhZ3gFB
6MXWEkaebpJWFd3rEDCG9ej637Ps1U1VjTHwYQctQPgA
6WEGfej9B9wjxRs6t4BYpb9iCXd8CpTpJ8fVSNzHCC5y
6epKradsryNLSpYse3bgPzRf9pYJPxCesySB9iWMU9Bx
6tc2rUdy9KtXerG6xJHQuhXJQQuZ3aa9BNk4iSgQJerm
6u5iT4CXPkvsTxBcKmqb8PrKtFiS5vFEcZKPserSD4Uy
71BoAzgL9bYe56twBXUm97427tSQXpxa3MVyCkdrHUU9
768Ds7vefiMEEtYcgFtAG1mcY1mV8kp7yJ8wBXzdF2zK
79Um5X1V2hH8MRNgwMoQ4mYpxJyyAqEzytutj33JVFp3
7G9hUEyKbxLdRmvNwpe5V1D23gXdcXoSuwoFRCBa2c2j
7WQeTuLsFrZsgnHW7ddFdNfhfJAViqH4mvcFZPQ5zuQ9
7hzGvUjrPuV4fXw1L6BBRPGAaWtonfwQEcuZ68P2UEqD
7ib6nm5Rkfk8JYrURjhSuc3Tv72YaVhB9sqR2EUK2B6j
7u3HeHxYDLhnCoErrtycNokbQYbWGzLs6JSDqGAv5PfF
82MBsafZDuhk81wzh5WR5CXin57RoeshmQQ5bjqaJnpD
83uY5PTT8WJx14nekM3YU7giDRsW35WSdCN9zaouiY3J
87qirNEvqcz96D2C5pf7zTBQPNaf2zGGhoyoVwAbyJzb
892aBJD5Jnkwk2Nv7vWkbhPKHEzE7dPWQ7f9rCnBZnUQ
8AWS7Lced7CameCeVxEcLwGtVa8wXBrx6FF47uEJwAgR
8BNUWRSibVasaAmhYpBCFpGgMisGKfVAf9ho3Cmf6vjr
8BUKjz331boy68nYH3jw3ny9xbzd2hF8MQoJ7dijiWzk
8HSD2nPZnxwZovJ6KQJyJW1dQSo28rWPndJpULriAV3G
8Lq7qua96W2sWiNq4c6M6wyN2Za2F1mcJSoAhAoHCUDn
8gRpXAAW9Acjdafzbpq5yp3f1fEsSwwkWhGyMfwFQPL7
8iz1qJzJc9q7kiqWMz53sW3soMYCFKj1icGxid74cYGW
8jhQRpCZSQc5yoCMZygQgkcpbiKG4CvHfVM1pgkAkX7k
8vR8ZAVz8aYbrTCzzhwa2vHedzSdjn5T3VHoVtW8T6bd
8yC2dv9CvymRXUgwUp3W72RuoFwPyWHRErvx1XkzCjoH
9A6U9yAJTkrENJWqonhtYdipyCNxSDGgGC95B8PDhKZQ
9FSTpEnDNkUTfP9cm5hSTWHKMMC2DMUz6NjaULowXauc
9HCiPBdadKPeyv8MBFKCCdnhvsWHmRbxiPtUNtPLBQns
9WaNdZHcgxqLgyJsmrL1f5DPkUdaTphvNBeUxXmt5Hx5
9Y7uwXgQ68mGqRtZfuFaP4hc4fxeJ7cE9zTtqTxVhfGU
9mXeMbtYRYWjtHaxtKYQjF7kXcemqwB5tZNNDkYiWx8S
9qfHPb9ckpbfqeqHpNHM4mf5urHfGwJV6MA1wtEHpFxV
9qhLhVw1k8vYFiJVmzugpsfK8vtT44V8hj4qmZTqAUDJ
9tN8sAJfHU4FppipfRdByfxH9xtWSjzDBor1nwemM6FZ
9unJvnXCP5WwNfAobeSXJda3BQx71bi8gJePdmFux6RU
9wmqLq3n3KdQBbNfwqrF3PwcLgZ9edZ7hW5TsaC3o6uj
A1p6VfsiSz3YXDahpaBoVz4VJJst6hXqXU6Gs6yHjT4k
A7x26tdtGNEVMrmpswh1pwfvsK3fsyPp1dr5nxCVwdvW
ATa6FB1GPS5cRwPeSxBZiesA5xnF72RNPjheBdV1yTNo
AYninZeX272BYiEVZNa7wnebFVN49ncEMfNK1M1rAg4X
AcaS5k2EpvSbmoj7Kmt4vi5U11dfPTgjLYwNP2pSxkaK
ApPhTXdqEBxd3aCGENbJDga11ncAXqGcdgBYU8PdzVoD
AvJVqfm3Ftb4gucEo9XrRk5bd1YtghBgmtBZPYB2TqAS
AyiZkEwVaqmtXv3eg5265DYteQqrXmxXTU4dXXfzBZmR
B4yNDb8gHmiTx8UgkmzsBxDGSCQj1XJkPGTQoFbp6ED2
B5ZCZmraEAL4angM75axY47ghHtRcQofhVtXir54F1cF
B75uBWgHd9iEwWt4wbs3LS7bqP43ef2cBeyfKCf8m3SD
B7a2Dmdnfg8zfZX2814d6Xo6ctxs22jnTuCcjTq5KcPD
B8zJcFyc6qH5BeVthzaptq1hZP4BN9XkS16hym4iG7w5
BBmb1SYx1MiJjeCFbGtrP8FcV9XJ3uYd4dLHhe1NbwAP
BJnbcRHqvppTyGesLzWASGKnmnF1wq9jZu6ExrjT7wvF
BNx8GBurdHVpn1hY1yeHBU2dVR53Rxd55cpeAnUDF8jm
BP4ktJXJTw7SaQgehV9oYqes2sPVcRq3hy9AVPYXXkC1
BTdqTuztcy9PBhvRjJ5psprFtaJUP5YP9mXbqvgrMXeg
BU6d8mMqKoM674XhYEXpNjsf5n3ojhXezgG1K72UMZsB
BUJjB7FDHwszy8BRUvNXf1NvrX4ng76yyXMj31KUem7F
BVJ1FvFfYuLbGX4qDNezqU6z2N3p8M2XNeGzabm86BzE
Bg2uoQRcsKY3pwxYHPAhMf9Ra1sbuGbhD6oG7uqPKyYN
BmEu1sW2xT4pNHYiNpPHptQa7yQQYHrLjxMocC61kSKn
BmqR4QB8iZdsVhkuMZLnqCQMkZ3VuE1zrsTmJVV3LZXM
Bmx5w6MVBE7UEXdLnMfVdNCZrhtAQpHSh1PnGu1Wgs4y
BrjE9h3BHo7CCCit4JEDkwXh3RfCHRgt9qwzgLeSGRDR
Bs49f8XoVWhuecLSVWvZR3UhkdJnKrK4qPCtfv3kJr44
Btu8835QDYgdTnMJJBSidbfQhrZzryZbMhCpty6h6Xdk
BvDexdqLtFEaTftxsAp2p3nZ8irkkGWfbEus92KrD9ac
ByDZEhPFU5tEEqbfusjsZhzibx6VMPWXegV2pV5wRjpu
ByYiZxp8QrdN9qbdtaAiePN8AAr3qvTPppNJDpf5DVJ5
C1kyTyQDF6XuJXvYEJPt8ALYuDQmk7FpocR7ivfFuHjR
C2zvgZbVhq4Np9bUuPes51rY4TNkp8TFhG9ZAN2PmLtJ
C7h9YnjPrDvNhe2cWWDhCu4CZEB1XTTH4RzjmsHuengV
CALjMMRmcf9DhkZRKq8wdXjYcP8Qt9qTq5N3qrrww1YA
CF32kn7AY8X1bW7ZkGcHc4X9ZWTxqKGCJk6QwrQkDcdw
CLaP7aQkFWHJnfp6YRjCsX9h74b6neV2gpLeZf5HgiWH
CTthJu49dgPkCgu9TKQProuaQnkHsRPQV33sSJ96vxpG
CmVGoWS6Gge9qyBcUBihWz7UfBhp54y3eZ7fgKswy13M
Co6b4GKsxyE8fs1hTPqPVBp17xaFnLc4r9bpC9SdNzrj
CqAoLuqWtavaVE8deBjMKe8ZfSt9ghR6Vb8nfsyabyHA
CuSNbDHVEXGfptpnbDRW5VxTRhGsz7BrudK95cJhH8uV
CxFxCT3bZg9wq5hsQp6Tt6QzHp3dotccXWeAU2Vdq82P
CyyFApdfEzHM5dVowALutPiL3fZepMrThtQUed77A1KN
D2oBNTDNDTkrsN4Tna18NSjZJL3sBj3fj4XMbraFiHpL
D4RkHwxpKGXDkWxeqCAZme5e6Hx6cWLnj8z69L4CVNts
DB4MaCd6VFX9dgHSHituww8PPHbEUpMAb4LotDpy9iB
DL9cKMMfsgv7x36nCzNNxEWqMMyWZtoGV8FoVFu9fNiD
DLwibRz7UuY1v2DHwxJSTxFaffrZm8WbfYHvJPusdTGC
DTMCA4DDiKMSZJKSZjhevRsxuusCVHPSuiMVnHVTk75a
DTkFbetMoo6WpKxfU4qK7Ly3JCHt6krxq7Yscbd9y1qv
Dih15HhznM5PR8JRZf9tJQgsC7a9JMBKmw3JTsBJg14L
DmSeodmEWqUEoMwxTHHNs2C7AxKnbgHTsnKfP2trWFCc
Dq6Jm6fN1ENYQpjo5XaiUdH6XU28KET1RXyfVUVfcxcT
DuLVJrwornWA71P5uhttFQncvjezfDLT8mFE7QZ2JYkL
DvW8rL5Gn1DSJoVUSXuEQngMq4mj5bjMdS4ggqsRq6Bt
Dwg1aeZFYtsyMEkoyJn2ak8pPqaXMWd1uui6FBkM1872
DxXdAyU3kCjnyggvHmY5nAwg5cRbbmdyX3npfDMjjMek
DyJESd8ezfgB1JsyaHybM6fUK63D7r7EFe5JAvRw26Tq
E2xvbPWnyA85WnaVvj9aZKmeqbyc27FSqhdReGanLzAC
E6Tq3XV4Dgqx1QwEUT1u4goM7794sPmb1cGvr7V4Xf6J
E6UUxGzgDwL44yHySozsJM1dhdnNgVXK1RtwprdwPcjV
EPxMi6tavt5oBG55VQ8hVLZLJjcBMyvH827ffZxkQgSj
ER9fWfY6jk3RfqsdXrEH9VbF8TECZE6XCZMjauF6yiRz
Ecj4UjD3PL6tziQs2gyP3izZDPEirR5cihv6SaRZzBv8
EdF2tebvCQbtmZABgrMvDuuMSZhUr2nBkJmqw91zq6XD
EfMfHJBLqugwxaJepfVMKm9YZxecmpXmosNZkUAMUyZM
EyV4jxSMd6vpuRgrxMFem7CKRhcB4Vv6WMRDtxPQNP4
F4Pn9mAvbUazDmWET5yYATTiyLHLaCRTWgGex4tiMXAs
F4uLsGZT4YnHDcemtoYDz2LBZKLmwTB1wzkwS6oqygvy
FK3qLdkzKS4TBfQbHmKguNJfaRjMp2hT2u1zqF6raVmD
FPRzfcyLEx8XFmUfTaYZcf4HG2SDmxdybQgm7uoHtJ4z
FgTJG43cQCBKTgffjZzybGTzjDWsBfPhk4uYF6eSmMY8
FteaGMVCLDF4eonrTiQkRQ5kby5ohwCfaMD2mNiPkZL7
G3XWrUyeWHkEmLeQTLNXT4FjZ3ihFkvRGAALz1jdycST
GBJ3bzUiMfwC9ugaF3MM68EXMDyTUb5UryRRAcVjEowd
GMqmFygF5iSm5nkckYU6tieggFcR42SyjkkhK5rswFRs
GR7qNC65aExUM8CRP7t2EMXjweAVeaYE3qYGcs2LeQXZ
GUaPykdT9qVDz95XHQiPXaqDVx4yfDtYnfCFa9Th2L9r
GVDUXFwS8uvBG35RjZv6Y8S1AkV5uASiMJ9qTUKqb5PL
GZVi6AnNEwRQ4Xh3whTds5DkThp3tEs61ErAca9KLX3W
GgBFTqCLVnqbt8zedoUqigCrQD7Nh2QhCVrDb7AQohKa
GjY9kg9XTSErTqAAy4ikBWBxHrh6xh9GZnpLLTY33dXe
GtHxC8B1yTsokkcku2yFy2M26yUph1FCyGuANGWLNTrz
GzTz3G6DV9jmRBf6F3QMH5bSEmEzrLDhgBv5gGo29i1
H6euL2N9Qk8HY7LwKKgVwYkXE7WVbvdWwPPU18R1qQ9e
H6rHXmXoCQvq8Ue81MqNh7ow5ysPa1dSozwW3PU1dDH6
HMNm3ZrAvG4zKVv5zpMDA6DKduc612156RUsdAAZf4TC
HVMujrsu1QKnF5uNW9WkUJD2qidsWpwqL6CXE7pQnkRg
HaDMWn9GcAu4tVARYsLdMHex2KZWredGGj75LKfECtHX
HcbrF4YTniFFtTfVcZiEVRi4SNKCNSLhE7bGTNWXL7qw
HmBbJzGYmWYjabEPAx4ReoAGHujpfXCT7jSLfeBDXV3d
Hre6S8qBFvumQZy7KxBuQXqaV95R7gJknAXKwTXRLBAm
J21qWrb66pvEYhk24P98JYNHamxGFDcGZB4pYuSuMCBr
J9s7wvFPpFbbNGQQXA5Cfv7fytxiFrHrt8nLEVf7RmRh
JBV6rJdxwMPfKbuPGar8Roay32osMAoQbsZQ4yrJczVF
JEHjKcf2JhU6sZTsGSAZ31XCMRcQqDkZ5rTB2cFYz7XZ
QCif94ezBGkSUbEVTQuoxANCBS34yghMxTjDY25bzio
SZ8MbzSojH84K41jYGUvMJDSCTCWgemh3vanWtCx181
bdHq1JFTkjJKGdPEfvVTND1T83wVL8wcTpBy34xFFn4
e9X49MS2NSz7uN1RkfZwdViDDVS8gMmxGynB7oCkQET
eNLm5e5KVDX2vEcCkt75PpZ2GMfXcZES3QrFshgpVzp
fWfo1D8NDxCrZzjDkwesa6ZX9E22vkXaWqwF9rk7yFq
xZnGP1EEWSarMdTGf6oSBcMKUw7rh6XSnyTmtDYX7py
""".split()

# kToken mint -> reserve; immutable, so cached for the process.
_ctoken_reserves: dict[str, str] = {}


@attr.s(auto_attribs=True, frozen=True, slots=True)
class Obligation:
    market: str
    deposits: list[tuple[str, int]]  # (reserve, ctokens)
    borrows: list[tuple[str, int, int]]  # (reserve, cumulative rate, borrowed sf)


@attr.s(auto_attribs=True, frozen=True, slots=True)
class Reserve:
    mint: str
    market: str
    collateral_mint: str
    total_supply_sf: Decimal  # projected to now
    ctoken_supply: int
    cumulative_borrow_rate: Decimal  # projected to now, same scale as obligation's

    def deposit(self, ctokens: int) -> int:
        if not self.ctoken_supply:
            return ctokens
        return int(ctokens * self.total_supply_sf / (SF * self.ctoken_supply))

    def borrow(self, obligation_rate: int, borrowed_sf: int) -> int:
        if not borrowed_sf:
            return 0
        if not obligation_rate:
            raise DecoderLayoutError('borrow with zero cumulative borrow rate')
        return int(borrowed_sf * self.cumulative_borrow_rate / obligation_rate / SF)


def decode_obligation(account: RawAccount, owner: str) -> Obligation:
    expect(account, OBLIGATION_DISC, OBLIGATION_SIZE)
    r = Reader(account.data, 32)
    market, obligation_owner = r.pubkey(), r.pubkey()
    if obligation_owner != owner:
        raise DecoderLayoutError(f'{account.pubkey}: owner {obligation_owner}')

    deposits = []
    for i in range(8):
        reserve = r.at(96 + i * 136).pubkey()
        if reserve != NULL:
            deposits.append((reserve, r.u64()))
    borrows = []
    for i in range(5):
        reserve = r.at(1208 + i * 200).pubkey()
        if reserve != NULL:
            rate = int.from_bytes(r.bytes(32), 'little')
            borrows.append((reserve, rate, r.skip(24).u128()))
    return Obligation(market, deposits, borrows)


def decode_reserve(account: RawAccount, now: datetime) -> Reserve:
    expect(account, RESERVE_DISC, RESERVE_SIZE)
    r = Reader(account.data, 16)
    last_slot = r.u64()
    last_timestamp = r.skip(4).u32()
    market = r.pubkey()
    mint = r.at(128).pubkey()
    available, borrowed_sf = r.at(224).u64(), r.u128()
    rate = int.from_bytes(r.at(296).bytes(32), 'little')
    fees_sf = r.at(344).u128() + r.u128() + r.u128()
    collateral_mint, ctoken_supply = r.at(2560).pubkey(), r.u64()
    host_fixed = Decimal(r.at(4858).u16()) / 10_000
    basis = r.at(4865).u8()
    take = Decimal(r.at(4870).u8()) / 100
    r.at(4920)
    curve = [(r.u32(), r.u32()) for _ in range(11)]

    if basis == BASIS_PER_SECOND:
        # A per-second reserve always has a timestamp; 0 only predates v1.25.
        elapsed = int(now.timestamp()) - last_timestamp if last_timestamp else 0
        per_year = SECONDS_PER_YEAR
    elif basis == BASIS_PER_SLOT:
        elapsed, per_year = account.slot - last_slot, SLOTS_PER_YEAR
    else:
        raise DecoderLayoutError(f'{account.pubkey}: interest basis {basis}')
    elapsed = max(elapsed, 0)

    total_sf = available * SF + borrowed_sf - fees_sf
    utilization = Decimal(borrowed_sf) / total_sf if total_sf > 0 else Decimal(0)
    growth = compound(borrow_rate(utilization, curve) + host_fixed, elapsed, per_year)
    fixed_growth = compound(host_fixed, elapsed, per_year)
    # New interest minus the host fixed part and the protocol take goes to depositors.
    supplier_interest = borrowed_sf * (growth - fixed_growth) * (1 - take)
    return Reserve(
        mint=mint,
        market=market,
        collateral_mint=collateral_mint,
        total_supply_sf=total_sf + supplier_interest,
        ctoken_supply=ctoken_supply,
        cumulative_borrow_rate=rate * growth,
    )


def decode_ticket(account: RawAccount, owner: str) -> tuple[str, int]:
    """(reserve, queued ctokens) of a withdraw-queue ticket."""
    expect(account, TICKET_DISC, TICKET_SIZE)
    r = Reader(account.data, 16)
    if r.pubkey() != owner:
        raise DecoderLayoutError(f'{account.pubkey}: ticket owner != {owner}')
    return r.pubkey(), r.at(112).u64()


def borrow_rate(utilization: Decimal, curve: list[tuple[int, int]]) -> Decimal:
    """Piecewise-linear annual borrow rate (`BorrowRateCurve`, bps points)."""
    utilization = min(utilization, Decimal(1)) * 10_000
    for (u0, r0), (u1, r1) in zip(curve, curve[1:]):
        if utilization <= u1:
            if u1 == u0:
                return Decimal(r0) / 10_000
            return (r0 + (r1 - r0) * (utilization - u0) / (u1 - u0)) / 10_000
    return Decimal(curve[-1][1]) / 10_000


def compound(rate: Decimal, n: int, per_year: int) -> Decimal:
    """The program's third-order approximation of (1 + rate/per_year)^n."""
    b = rate / per_year
    return 1 + b * n + b * b * n * (n - 1) / 2 + b**3 * n * (n - 1) * (n - 2) / 6


def market_name(account: RawAccount) -> str:
    expect(account, MARKET_DISC, MARKET_SIZE)
    name = Reader(account.data, 3248).bytes(32).rstrip(b'\0')
    return name.decode('utf-8', 'replace').strip() or account.pubkey


def shared(ctx, pk: str) -> RawAccount:
    if pk not in ctx.shared:
        raise DecoderLayoutError(f'klend account {pk} was not fetched')
    return ctx.shared[pk]


def load(rpc, ctx, keys) -> None:
    """Reads the keys not in ctx.shared yet, in one getMultipleAccounts."""
    if missing := sorted(set(keys) - ctx.shared.keys()):
        fetched = rpc.get_multiple_accounts(missing)
        ctx.shared.update((pk, a) for pk, a in fetched.items() if a)


@cache
def market_authorities() -> frozenset[str]:
    return frozenset(
        find_program_address([b'lma', base58.b58decode(m)], PROGRAM)[0] for m in MARKETS
    )


def wallet_receipts(owner: str, ctx, claims_mint) -> list[RawAccount]:
    """Claimed wallet token accounts as their SPL layout prefix (mint, owner,
    amount), so parse needs no token-account read. Same filter as SolanaApi's
    receipt drop: fungible (decimals > 0) and non-zero."""
    held = []
    for a in ctx.token_accounts(owner):
        info = a['account']['data']['parsed']['info']
        amount = int(info['tokenAmount']['amount'])
        if amount and info['tokenAmount']['decimals']:
            held.append((a, info['mint'], info['owner'], amount))
    infos = ctx.mints(mint for _, mint, _, _ in held)
    return [
        RawAccount(
            pubkey=a['pubkey'],
            owner=a['account']['owner'],
            data=base58.b58decode(mint)
            + base58.b58decode(user)
            + amount.to_bytes(8, 'little'),
            slot=0,
        )
        for a, mint, user, amount in held
        if claims_mint(mint, infos[mint])
    ]


def decode_held(account: RawAccount, owner: str) -> tuple[str, int]:
    """(mint, amount) of a `wallet_receipts` account."""
    r = Reader(account.data)
    mint, user = r.pubkey(), r.pubkey()
    if user != owner:
        raise DecoderLayoutError(f'{account.pubkey}: token owner != {owner}')
    return mint, r.u64()


def ctoken_reserve(rpc, mint: str) -> str:
    if mint not in _ctoken_reserves:
        found = rpc.get_program_accounts(
            PROGRAM, [memcmp(0, RESERVE_DISC), memcmp(2560, mint)], data_slice=(0, 0)
        )
        if len(found) != 1:
            raise DecoderLayoutError(f'kToken {mint}: {len(found)} reserves')
        _ctoken_reserves[mint] = found[0].pubkey
    return _ctoken_reserves[mint]


class KaminoLendDecoder(Decoder):
    protocol = Protocol.from_api(
        protocol_id='sol_kamino',
        chain='sol',
        name='Kamino',
        site_url='https://app.kamino.finance',
        user_deposit=0,
        has_supported_portfolio=True,
    )
    program_ids = (PROGRAM,)

    def claims_mint(self, mint, info):
        return bool(info.decimals) and info.mint_authority in market_authorities()

    def fetch(self, rpc, owner, ctx):
        obligations = rpc.get_program_accounts(
            PROGRAM, [memcmp(0, OBLIGATION_DISC), memcmp(64, owner)]
        )
        # Most ticket owners have no obligation left, so this cannot be gated on
        # the obligations: one more gPA per wallet.
        tickets = rpc.get_program_accounts(
            PROGRAM, [memcmp(0, TICKET_DISC), memcmp(16, owner)]
        )
        held = wallet_receipts(owner, ctx, self.claims_mint)
        keys = set()
        for account in obligations:
            o = decode_obligation(account, owner)
            keys.add(o.market)
            keys.update(d[0] for d in o.deposits)
            keys.update(b[0] for b in o.borrows)
        outside = {decode_ticket(t, owner)[0] for t in tickets}
        outside.update(ctoken_reserve(rpc, decode_held(a, owner)[0]) for a in held)
        load(rpc, ctx, keys | outside)
        # Their markets, for the pool name; usually read already.
        load(rpc, ctx, {Reader(shared(ctx, pk).data, 32).pubkey() for pk in outside})
        return {a.pubkey: a for a in obligations + tickets + held}

    def parse(self, owner, accounts, ctx):
        reserves = {}

        def reserve(pk: str) -> Reserve:
            if pk not in reserves:
                reserves[pk] = decode_reserve(shared(ctx, pk), ctx.now)
            return reserves[pk]

        pools = []
        # reserve -> {asset type: ctokens} queued in tickets or held in the wallet
        outside = defaultdict(lambda: defaultdict(int))
        held = defaultdict(int)  # kToken mint -> amount
        for pk, account in sorted(accounts.items()):
            if account.owner in TOKEN_PROGRAMS:
                mint, ctokens = decode_held(account, owner)
                held[mint] += ctokens
                continue
            if account.data.startswith(TICKET_DISC):
                reserve_pk, ctokens = decode_ticket(account, owner)
                outside[reserve_pk][AssetType.DEPOSITED] += ctokens
                continue
            o = decode_obligation(account, owner)
            # A market may list one mint in several reserves; one item per mint.
            totals = defaultdict(int)
            for reserve_pk, ctokens in o.deposits:
                res = reserve(reserve_pk)
                totals[res.mint, AssetType.LENDING] += res.deposit(ctokens)
            for reserve_pk, rate, borrowed_sf in o.borrows:
                res = reserve(reserve_pk)
                totals[res.mint, AssetType.LENDING_BORROW] += res.borrow(
                    rate, borrowed_sf
                )
            items = [item(m, a, t, ctx) for (m, t), a in totals.items() if a > 0]
            if items:
                name = market_name(shared(ctx, o.market))
                pools.append(make_pool(self.protocol, pk, name, items))

        if held:
            by_ctoken = {
                Reader(a.data, 2560).pubkey(): pk
                for pk, a in ctx.shared.items()
                if a.owner == PROGRAM and a.data.startswith(RESERVE_DISC)
            }
            for mint, ctokens in held.items():
                if mint not in by_ctoken:
                    raise DecoderLayoutError(f'reserve of kToken {mint} not fetched')
                outside[by_ctoken[mint]][AssetType.LENDING] += ctokens

        for reserve_pk, ctokens in sorted(outside.items()):
            res = reserve(reserve_pk)
            amounts = {t: res.deposit(c) for t, c in ctokens.items()}
            items = [item(res.mint, a, t, ctx) for t, a in amounts.items() if a > 0]
            if items:
                name = market_name(shared(ctx, res.market))
                pools.append(make_pool(self.protocol, reserve_pk, name, items))
        return pools
