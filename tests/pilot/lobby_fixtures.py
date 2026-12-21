def lobby_frame(venue='大众场', fee=0, balance=200000):
    return {'phase': 'LOBBY', 'venue': venue, 'highlighted_venues': [venue],
            'venue_buttons': {'大众场': (492, 626), '新贵场': (960, 626), '富豪场': (1427, 627)},
            'venue_fees': {'大众场': 0, '新贵场': 50000, '富豪场': 100000} | {venue: fee},
            'entry_fee': fee, 'match_fee': fee, 'lobby_balance': balance, 'match_point': (1731,1060)}
